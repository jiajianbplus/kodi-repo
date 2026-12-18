#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ELEC Monitor — 多平台副屏遥测服务（采集 + 内置 HTTP）

支持三个平台，同一份代码自动识别：
  * LibreELEC (x86_64)   —— /proc + /sys 齐全，RAPL / hwmon / DMI 可直接读
  * CoreELEC  (ARM)      —— 无 hwmon / RAPL / DMI，温度走 thermal_zone、GPU 走 Mali
  * Windows  (Kodi 版)   —— 没有 /proc /sys，改走 Win32 API（ctypes）与注册表

设计约束：
  * 根文件系统是只读 squashfs，不能 apt/opkg/pip 安装任何东西
  * 因此本文件只使用 Python 3 标准库，零第三方依赖
  * 所有落盘内容一律放在可写目录（ELEC 为 /storage，Windows 为 Kodi userdata）
  * 所有设备探测一律「有则读、无则降级」：优先真实传感器，读不到就用既有兜底，
    任何一条取值路径失败都不得影响其它指标或采样线程

用法：
    python3 collector.py [-p 8099] [-b 0.0.0.0]

接口：
    GET /               手机仪表盘页面
    GET /api/metrics    遥测 JSON
    GET /api/system     系统信息清单（顶栏「系统信息」面板，1 秒缓存，与主页同节拍）
    GET /api/health     健康检查
    GET /api/wolmac     本机网卡 MAC（App 的唤醒地址，第一次连上自动记住）
    GET /api/peers      已添加的设备清单（网页 / App 共用，落盘 peers.json）
    POST /api/peers     增删设备（add / del，新增会自动同步给清单里的其它盒子）
    POST /api/wol       网络唤醒清单里的某台（网页发不了 UDP，由本机代发魔术包；4.38）
    GET/POST /api/marks 片头/片尾标记：4.35 起复用 peers 清单在多台盒子间自动合并同步
    4.37 Emby 播放只把条目推给盒子上的 Emby for Kodi Next Gen，由盒子自己起播

作者：我是小白   版本：4.4
"""

import glob
import hashlib
import json
import os
import posixpath
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import pan115                             # 115 网盘：登录 / 扫码 / 目录
except Exception as _pan_exc:                 # noqa: BLE001
    pan115 = None
    print("[warn] 115 网盘模块不可用: %r" % (_pan_exc,), file=sys.stderr)

try:
    import xiaoi                             # 小爱同学：账号 / 音箱 / 对话轮询
except Exception as _xa_exc:                  # noqa: BLE001
    xiaoi = None
    print("[warn] 小爱同学模块不可用: %r" % (_xa_exc,), file=sys.stderr)

try:
    import emby_client                       # Emby：代理 / 图片缓存 / 同步（3.45）
except Exception as _emby_exc:                # noqa: BLE001
    emby_client = None
    print("[warn] Emby 模块不可用: %r" % (_emby_exc,), file=sys.stderr)

try:
    import lyrics                            # 动态歌词：按文件名搜 LRCLIB（4.14）
except Exception as _lyr_exc:                # noqa: BLE001
    lyrics = None
    print("[warn] 歌词模块不可用: %r" % (_lyr_exc,), file=sys.stderr)

from platform_profile import (device_alias, device_info,
                             save_device_alias, sync_device_into_profile)
import power_ctl                     # 电源键：休眠 / 关机（仅 x86 LibreELEC 可用）
from urllib.parse import urlsplit

APP_NAME = "elec-monitor"
VERSION = "4.4"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(BASE_DIR, "web")

# 4.8：运行时数据目录 —— Kodi 的 userdata/addon_data/service.elecmonitor/。
# zip 安装 / 升级按「整目录换新」装插件，插件目录里的配置与登录凭证会被清掉
# （2026-12-09 用户报告每升一次级就要全部重弄）；数据目录 Kodi 从不动。
# data_dir 导入时会把旧版落在插件目录里的数据搬过来（只补缺）。
import data_dir
DATA_DIR = data_dir.DATA_DIR
CONF_PATH = data_dir.get("config.json")
HISTORY_LEN = 60          # 保留最近 60 个采样点（约 60 秒）


def nic_mac():
    """本机网卡 MAC + 网卡名 —— 给 App 的「唤醒」用（GET /api/wolmac）。

    3.15 起 App 的「添加地址」里不再让用户手填 MAC（那是唯一需要查资料的一格，
    填错就唤醒不了），改成第一次连上盒子时问这一条、自己记住。
    只读 /sys/class/net/<iface>/address：LibreELEC / CoreELEC 恒有 eth0，
    排序把 eth* 放最前，en* / wlan* 依次兜底，跳过 lo 与全零地址；
    Windows 没有 /sys，退回 uuid.getnode()（同一块网卡，格式化成 6 组十六进制）。
    只读、不发包、不唤醒，与电源键那条链路完全无关。
    """
    try:
        names = [n for _, n in socket.if_nameindex() if n and n != "lo"]
    except (AttributeError, OSError):
        names = []

    def rank(n):
        return 0 if n.startswith("eth") else (1 if n.startswith("en") else 2)

    for n in sorted(names, key=lambda x: (rank(x), x)):
        try:
            with open("/sys/class/net/%s/address" % n, "r") as f:
                mac = (f.read() or "").strip().upper()
        except OSError:
            continue
        if re.match(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$", mac) and mac != "00:00:00:00:00:00":
            return mac, n
    try:
        import uuid
        node = uuid.getnode()
        if node and ((node >> 40) & 1) == 0:        # 首字节的组播位为 0 = 真实网卡
            h = "%012X" % node
            return ":".join(h[i:i + 2] for i in range(0, 12, 2)), "uuid"
    except Exception:                               # noqa: BLE001
        pass
    return "", ""


def cpu_arch():
    """运行架构：arm64 / armv7 / x86_64 / x86 / 其它。

    只用 os.uname（POSIX 必有），不引入 platform 模块 —— Kodi 内嵌解释器里
    platform 会去跑子进程/读 os-release，既慢又可能被裁掉。

    注意「64 位内核 + 32 位用户态」：CoreELEC 的 Amlogic 盒子 os.uname() 报
    aarch64，但用户态 Python 与 libav* 都是 armv7（32 位）。对插件而言真正
    决定二进制 ABI 的是解释器位宽，所以按 sys.maxsize 区分 arm64 / armv7。
    Windows 没有 os.uname，改读 PROCESSOR_ARCHITECTURE（32 位进程另有
    PROCESSOR_ARCHITEW6432 记录真实机器架构）。
    """
    if os.name == "nt":
        a = (os.environ.get("PROCESSOR_ARCHITEW6432")
             or os.environ.get("PROCESSOR_ARCHITECTURE") or "").lower()
        if a in ("amd64", "x86_64"):
            return "x86_64"
        if a == "arm64":
            return "arm64"
        if a in ("x86", "i386", "i686"):
            return "x86"
        return "x86_64" if sys.maxsize > 2 ** 32 else "x86"
    try:
        m = (os.uname().machine or "").lower()
    except (AttributeError, OSError):
        m = ""
    wide = sys.maxsize > 2 ** 32          # True = 64 位用户态
    if m in ("aarch64", "arm64") or m.startswith("arm"):
        return "arm64" if wide else "armv7"
    if m in ("x86_64", "amd64"):
        return "x86_64"
    if m in ("i386", "i486", "i586", "i686", "x86"):
        return "x86"
    return m or "unknown"


ARCH = cpu_arch()
IS_ARM = ARCH.startswith("arm")

# Amlogic 解码器（VDEC）占用只在 ARM 引入：x86 / Windows 连模块都不 import，
# 这两台的采集路径与产物保持原样。
VDEC = None
if IS_ARM:
    try:
        import vdec_arm as VDEC
    except ImportError:
        VDEC = None

DEFAULT_CONF = {
    "port": 8099,
    "bind": "0.0.0.0",
    # 左上角名称只取系统配置的主机名（socket.gethostname，原样保留大小写），
    # 不再读 host_name；旧配置里若残留该键会被忽略。
    "cpu_name": "",        # 留空则自动读取 /proc/cpuinfo
    "gpu_name": "",        # 留空则自动推断
    "smooth": 0.45,        # CPU/GPU 百分比 EMA 平滑系数，0 = 不平滑
    # CPU 功耗：优先 RAPL 真实读数；只有在读不到时才用「使用率模型」估算，
    # 下面两个值仅影响估算模式，按机器实际 TDP 填可让估算更接近真值。
    "cpu_power_idle_w": None,   # 空闲功耗，None = 按厂商预设
    "cpu_power_peak_w": None,   # 满载功耗，None = 按厂商预设
    # 115 网盘 / 播放链路使用的巨库守护进程地址（留空 = 127.0.0.1:17654）
    "juku_api": "",
    # CPU 风扇转速：默认自动找（hwmon → 铭凡 EC 邮箱）。
    # fan_path 指定某个 fan*_input 文件；fan_cmd 用任意命令输出转速（取第一个数字），
    # 两者留空 = 自动。读不到时页面显示「—」，不影响其它读数。
    "fan_path": "",
    "fan_cmd": "",
}


# --------------------------------------------------------------------------
# 基础读取工具
# --------------------------------------------------------------------------
def read_text(path, default=""):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except (OSError, IOError):
        return default


def read_int(path, default=None):
    txt = read_text(path, "")
    if not txt:
        return default
    try:
        return int(txt)
    except ValueError:
        try:
            return int(float(txt))
        except ValueError:
            return default


class _Memo(object):
    """极简 TTL 缓存：把「每个客户端每帧都扫一遍 sysfs」合并成「每秒一次」。

    页面本身就是 1Hz 轮询，TTL 取 1s 不会让显示比改动前更旧；但多开一个页面、
    或多台手机同时看时，不必再重复打开同一批文件。取数失败不写缓存（下次照常重试）。
    """

    __slots__ = ("ttl", "lock", "ts", "val")

    def __init__(self, ttl):
        self.ttl = float(ttl)
        self.lock = threading.Lock()
        self.ts = 0.0
        self.val = None

    def get(self, fn):
        now = time.monotonic()
        with self.lock:
            if self.ts and now - self.ts < self.ttl:
                return self.val
        val = fn()
        with self.lock:
            self.val = val
            self.ts = now
        return val

    def reset(self):
        with self.lock:
            self.ts = 0.0
            self.val = None


# --------------------------------------------------------------------------
# 平台判定
#
# 三个平台共用同一份代码，靠能力探测而不是硬编码分支来决定读哪个节点：
#   libreelec / coreelec / windows 只影响「去哪读」，不影响对外的数据格式。
# --------------------------------------------------------------------------
IS_WIN = (os.name == "nt")


def _early_text(path):
    """read_text 的早期版本：平台判定在 read_text 定义之前就要用。"""
    try:
        with open(path, "r") as f:
            return f.read()
    except (OSError, IOError):
        return ""


def detect_platform():
    """返回 libreelec / coreelec / linux / windows。"""
    if IS_WIN:
        return "windows"
    for p in ("/etc/os-release", "/usr/lib/os-release", "/etc/release"):
        low = _early_text(p).lower()
        if "coreelec" in low:
            return "coreelec"
        if "libreelec" in low:
            return "libreelec"
    return "linux"


PLATFORM = detect_platform()
PLATFORM_LABEL = {
    "libreelec": "LibreELEC (x86)",
    "coreelec": "CoreELEC (ARM)",
    "linux": "Linux",
    "windows": "Windows (Kodi)",
}.get(PLATFORM, PLATFORM)

# 风扇转速是 x86 迷你主机/台式机的概念：ARM 盒子与 Windows 都没有可取的真实源。
# 该标志只控制「界面上要不要显示风扇那一栏」，取值逻辑本身三平台共用。
# 注：Windows 上若被动发现了主板风扇读数（见 sensors_win），build_snapshot 会
# 单独把 fan_ui 打开——有真读数就该显示，没读数则维持隐藏。
FAN_UI = (not IS_WIN) and (not IS_ARM)
# 4.5（用户 2026-12-08）：风扇转速一栏让位给实时网速，采集与显示整体「隐藏」——
# 取数代码（_fan_from_* / read_fan_rpm / 前端 fanTag）一行没删。把这个开关改回
# True、前端 SHOW_FAN 改回 true 即恢复风扇栏，网速栏同时自动让位。
FAN_ENABLED = False
# 实时网速：Linux（LibreELEC / CoreELEC）读 /proc/net/dev；Windows 没有这个文件，
# 界面上不出这一栏（免得常驻一个「—」）。
NET_UI = not IS_WIN

# 顶栏电源键是否出现，只裁决一次：x86 LibreELEC（x86 盒子）可休眠+关机，
# ARM CoreELEC（ARM 盒子）可关机+重启，Windows 没有。
POWER_SUPPORTED = power_ctl.supported(PLATFORM, IS_WIN, IS_ARM)
# 这台机器允许的动作集（服务端按它校验，前端按它渲染菜单）—— ARM 不含 sleep。
POWER_ACTIONS = power_ctl.actions_for(IS_ARM)


def _power_status():
    """顶栏电源键的状态：这平台能不能用、能做哪些动作、要不要写「叫不醒」的警告。

    `supported` 由 power_ctl.supported 裁决：
      · Windows —— 一律 False；
      · ARM CoreELEC —— 平台对 + 有 systemctl 即 True（CoreELEC 盒子实测 poweroff 真断电）；
      · x86 LibreELEC —— 还要 /sys/power/state 有 mem（否则谈不上休眠）。
    `no_wake` 是给前端的硬提示：ARM 关机后网卡断电、魔术包叫不醒，
    确认卡上必须写明「需按机身电源键开机」，且每次关机都要说（不落盘、不记忆）。
    """
    return {"ok": True, "plat": PLATFORM,
            "supported": POWER_SUPPORTED,
            "no_wake": bool(IS_ARM and POWER_SUPPORTED),
            "bios_hint_done": power_ctl.notice_done() if (POWER_SUPPORTED and not IS_ARM) else True,
            "actions": list(POWER_ACTIONS)}


# Windows 传感器补充模块（GPU 占用/显存/温度 + 被动复用已装的传感器程序）。
# 它是可选的：文件缺失、导入失败、或任何一项读数失败，都只是让对应字段为 None，
# 不影响其余采集与 HTTP 服务。
SENSORS = None
if IS_WIN:
    try:
        import sensors_win as SENSORS
    except Exception:                                  # noqa: BLE001
        try:
            _here = os.path.dirname(os.path.abspath(__file__))
            if _here not in sys.path:
                sys.path.insert(0, _here)
            import sensors_win as SENSORS
        except Exception:                              # noqa: BLE001
            SENSORS = None


def _sensor_bundle():
    """取一次 Windows 传感器快照；模块不可用或出错时返回空 dict。

    sensors_win 内部有 ~0.9 s 缓存，1 Hz 采样线程里多个采集点调它只会真正读一次。
    """
    if SENSORS is None:
        return {}
    try:
        return SENSORS.read_bundle() or {}
    except Exception:                                  # noqa: BLE001
        return {}


def sensor_probe():
    """给「是否提示安装 / 开启 LibreHardwareMonitor」用的极简探针（仅 Windows 有意义）。

    回答三个问题：有没有被动侧车（LHM / AIDA64）、有没有可用的 CPU 温度、
    以及这台机器上的 LHM 装没装/Web 服务开没开——最后一项用来区分
    「没装，建议装」和「装了但没开 Web 服务，只差一个勾」两种场景，
    否则对着已经装好的用户再喊一次"去安装"毫无意义。
    非 Windows 上直接返回 plat 与原因为空，调用方据此不提示。
    """
    if not IS_WIN:
        return {"plat": PLATFORM, "bridge_online": False, "bridge_provider": "",
                "cpu_temp_c": None, "cpu_temp_src": "", "acpi_state": "",
                "lhm_installed": False, "lhm_running": False,
                "lhm_web": False, "lhm_port": 0}
    b = _sensor_bundle()
    cpu = b.get("cpu") or {}
    lhm = b.get("lhm") or {}
    return {
        "plat": PLATFORM,
        "bridge_online": bool(b.get("bridge_online")),
        "bridge_provider": b.get("bridge_provider") or "",
        "cpu_temp_c": cpu.get("temp_c"),
        "cpu_temp_src": cpu.get("temp_src") or "",
        "acpi_state": ((b.get("diag") or {}).get("acpi_state") or ""),
        "lhm_installed": bool(lhm.get("installed")),
        "lhm_running": bool(lhm.get("running")),
        "lhm_web": bool(lhm.get("web")),
        "lhm_port": int(lhm.get("port") or 0),
    }


# --------------------------------------------------------------------------
# Windows 后端（Kodi for Windows）
#
# Windows 没有 /proc 与 /sys，全部改用 Win32 API / 注册表：
#   CPU 占用  GetSystemTimes（内核+用户-空闲，累计值差分，和任务管理器同源）
#   CPU 频率  注册表基准频率 × PDH「% Processor Performance」
#   CPU 核心  GetLogicalProcessorInformationEx(RelationProcessorCore)
#   CPU 型号  注册表 ProcessorNameString
#   内存      GlobalMemoryStatusEx
#   开机时长  GetTickCount64
#   磁盘      Get-PhysicalDisk（每块物理盘一条，避免分区重复计数）
#   GPU 型号  显示适配器类注册表键（跳过远程桌面/串流的虚拟显示器）
#   GPU 占用/显存   PDH 性能计数器（系统自带，任何显卡都有）
#   GPU 温度/功耗   NVIDIA NVML / AMD ADL（随显卡驱动装好的用户态 DLL）
#   CPU 温度/功耗/风扇  用户态无通用接口——只有机器上已运行着
#                       LibreHardwareMonitor / AIDA64 时才顺带读到，
#                       否则如实给 None（界面「—」），不编造读数。
#
# 所有调用都包在 try 里：任何一项失败只返回 None，不影响其它指标。
# --------------------------------------------------------------------------
if IS_WIN:
    import ctypes
    import ctypes.wintypes as _wt
    try:
        import winreg as _winreg
    except ImportError:            # 理论上不会发生，兜一层
        _winreg = None
else:                              # 非 Windows 上留空名，便于类型检查与阅读
    ctypes = None
    _wt = None
    _winreg = None

_WIN_CACHE = {}
_WIN_DISK_META = {}
_WIN_DISK_TS = [0.0]
WIN_DISK_TTL = 300.0     # 磁盘枚举要拉起子进程，别每 30s 一次；热插拔 5 分钟内可见
GPU_CLASS_KEY = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
# 远程桌面 / 串流软件会安装虚拟显示适配器，必须跳过，否则会当成真显卡
VIRTUAL_GPU_HINTS = ("virtual", "basic display", "remote", "idd", "parsec",
                     "todesk", "gameviewer", "sunlogin", "anydesk", "spacedesk")


def _reg(path, name):
    """读注册表值（字符串或整数）；失败返回 None。"""
    if not _winreg:
        return None
    try:
        with _winreg.OpenKey(_winreg.HKEY_LOCAL_MACHINE, path) as k:
            return _winreg.QueryValueEx(k, name)[0]
    except (OSError, ValueError):
        return None


def win_cpu_times():
    """累计 (busy, total)，单位 100ns。kernel 时间含 idle，故 busy = k+u-i。"""
    idle, kern, user = _wt.FILETIME(), _wt.FILETIME(), _wt.FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(
            ctypes.byref(idle), ctypes.byref(kern), ctypes.byref(user)):
        return 0, 0

    def _q(f):
        return (f.dwHighDateTime << 32) | f.dwLowDateTime

    total = _q(kern) + _q(user)
    return max(0, total - _q(idle)), total


if IS_WIN:
    class _WinMemStatus(ctypes.Structure):
        _fields_ = [("dwLength", _wt.DWORD), ("dwMemoryLoad", _wt.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]

    class _WinPdhFmt(ctypes.Structure):
        """PDH_FMT_COUNTERVALUE：状态码在前，double 在 8 字节偏移处。"""
        _fields_ = [("CStatus", _wt.DWORD), ("_pad", _wt.DWORD),
                    ("doubleValue", ctypes.c_double)]


def win_mem_info():
    """物理内存 MB：总量/可用/占用率，与任务管理器同源。"""
    m = _WinMemStatus()
    m.dwLength = ctypes.sizeof(_WinMemStatus)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
        return {"total_mb": 0, "used_mb": 0, "avail_mb": 0, "pct": 0.0}
    total = int(m.ullTotalPhys // 1048576)
    avail = int(m.ullAvailPhys // 1048576)
    used = max(0, total - avail)
    return {"total_mb": total, "used_mb": used, "avail_mb": avail,
            "pct": round(used * 100.0 / total, 1) if total else 0.0}


def win_uptime():
    k32 = ctypes.windll.kernel32
    k32.GetTickCount64.restype = ctypes.c_ulonglong
    return int(k32.GetTickCount64() // 1000)


def win_phys_cores():
    """物理核心数：数 RelationProcessorCore(=0) 条目（P 核 + E 核都算物理核）。"""
    if "cores" in _WIN_CACHE:
        return _WIN_CACHE["cores"]
    k32 = ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(4096)
    need = _wt.DWORD(0)
    k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(need))
    size = int(need.value or 0)
    n = 0
    if size:
        buf = ctypes.create_string_buffer(size)
        if k32.GetLogicalProcessorInformationEx(0, buf, ctypes.byref(need)):
            raw = bytes(buf)
            off = 0
            while off + 8 <= len(raw):
                rel = int.from_bytes(raw[off:off + 4], "little")
                sz = int.from_bytes(raw[off + 4:off + 8], "little")
                if sz <= 0:
                    break
                if rel == 0:
                    n += 1
                off += sz
    if not n:
        n = os.cpu_count() or 0
    _WIN_CACHE["cores"] = n
    return n


def win_cpu_name():
    v = _reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "ProcessorNameString")
    return re.sub(r"\s+", " ", str(v or "")).strip() or "Unknown CPU"


def win_cpu_vendor():
    return str(_reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
                    "VendorIdentifier") or "").strip()


def win_base_mhz():
    if "base_mhz" not in _WIN_CACHE:
        v = _reg(r"HARDWARE\DESCRIPTION\System\CentralProcessor\0", "~MHz")
        _WIN_CACHE["base_mhz"] = int(v) if isinstance(v, int) else 0
    return _WIN_CACHE["base_mhz"]


def win_freq_mhz():
    """当前主频 = 基准频率 × % Processor Performance（PDH，和任务管理器同源）。"""
    base = win_base_mhz()
    q = _WIN_CACHE.get("pdh")
    if q is None:
        q = False
        try:
            pdh = ctypes.windll.pdh
            hq, hc = _wt.HANDLE(), _wt.HANDLE()
            if pdh.PdhOpenQueryW(None, 0, ctypes.byref(hq)) == 0:
                cpath = ctypes.c_wchar_p(
                    r"\Processor Information(_Total)\% Processor Performance")
                if pdh.PdhAddEnglishCounterW(hq, cpath, 0, ctypes.byref(hc)) == 0:
                    pdh.PdhCollectQueryData(hq)
                    _WIN_CACHE["pdh_ts"] = time.monotonic()
                    q = (pdh, hq, hc)
                else:
                    pdh.PdhCloseQuery(hq)
        except Exception:                       # noqa: BLE001
            q = False
        _WIN_CACHE["pdh"] = q
    if q:
        # 速率计数器两次采集间隔太短会算出离谱值（实测首个点能翻到 2 倍），
        # 间隔不足 0.3s 就直接给基准频率，等下一秒再报实时值。
        if time.monotonic() - _WIN_CACHE.get("pdh_ts", 0.0) < 0.3:
            return base or None
        try:
            pdh, hq, hc = q
            if pdh.PdhCollectQueryData(hq) == 0:
                _WIN_CACHE["pdh_ts"] = time.monotonic()
                val = _WinPdhFmt()
                rc = pdh.PdhGetFormattedCounterValue(hc, 0x00000200, None,
                                                     ctypes.byref(val))
                if rc == 0 and val.CStatus == 0 and val.doubleValue > 0 and base:
                    return max(1, int(round(base * val.doubleValue / 100.0)))
        except Exception:                       # noqa: BLE001
            pass
    return base or None


def win_gpu():
    """返回 (型号, 显存 MB)。取显存最大的真实适配器，跳过虚拟显示器。"""
    if "gpu" in _WIN_CACHE:
        return _WIN_CACHE["gpu"]
    best = None
    if _winreg:
        try:
            with _winreg.OpenKey(_winreg.HKEY_LOCAL_MACHINE, GPU_CLASS_KEY) as k:
                total = _winreg.QueryInfoKey(k)[0]
                for i in range(total):
                    sub_name = _winreg.EnumKey(k, i)
                    if not sub_name.isdigit():
                        continue
                    desc, vram = "", 0
                    try:
                        with _winreg.OpenKey(k, sub_name) as sk:
                            desc = str(_winreg.QueryValueEx(sk, "DriverDesc")[0] or "").strip()
                            try:
                                vram = int(_winreg.QueryValueEx(
                                    sk, "HardwareInformation.qwMemorySize")[0])
                            except (OSError, ValueError):
                                vram = 0
                    except OSError:
                        continue
                    if not desc:
                        continue
                    if vram <= 0 and any(h in desc.lower() for h in VIRTUAL_GPU_HINTS):
                        continue
                    if best is None or vram > best[0]:
                        best = (vram, desc)
        except OSError:
            best = None
    if best:
        _WIN_CACHE["gpu"] = (best[1], int(best[0] // 1048576) if best[0] else None)
    else:
        _WIN_CACHE["gpu"] = ("", None)
    return _WIN_CACHE["gpu"]


def _ps_json(cmd):
    """跑一次 PowerShell 并解析 JSON；失败返回 None（绝不抛异常）。"""
    ps = "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8; " + cmd
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=15, creationflags=0x08000000)
    except Exception:                           # noqa: BLE001
        return None
    try:
        return json.loads((r.stdout or b"").decode("utf-8", "ignore") or "null")
    except ValueError:
        return None


def win_refresh_disks():
    """枚举物理磁盘：每块盘一条，逻辑分区不重复计数。结果缓存 5 分钟。"""
    now = time.time()
    if _WIN_DISK_META and now - _WIN_DISK_TS[0] < WIN_DISK_TTL:
        return
    data = _ps_json("Get-PhysicalDisk | Select-Object DeviceId,FriendlyName,"
                    "MediaType,BusType | ConvertTo-Json -Compress")
    if isinstance(data, dict):
        data = [data]
    meta = {}
    if isinstance(data, list):
        for it in data:
            if not isinstance(it, dict):
                continue
            bus = str(it.get("BusType") or "").lower()
            media = str(it.get("MediaType") or "").lower()
            dev = str(it.get("DeviceId") or "0")
            name = ("nvme%s" % dev) if bus == "nvme" else ("sd%s" % dev)
            if bus == "nvme":
                dtype = "nvme"
            elif "hdd" in media:
                dtype = "hdd"
            else:
                dtype = "ssd"
            meta[name] = {"type": dtype,
                          "model": re.sub(r"\s+", " ", str(it.get("FriendlyName") or "")).strip()}
    if not meta:                       # 老系统没有 Get-PhysicalDisk：退回固定盘符
        k32 = ctypes.windll.kernel32
        k32.GetLogicalDrives.restype = _wt.DWORD
        mask = k32.GetLogicalDrives()
        for i in range(26):
            if not (mask >> i) & 1:
                continue
            root = "%s:\\" % chr(65 + i)
            if k32.GetDriveTypeW(ctypes.c_wchar_p(root)) != 3:    # 3 = 固定盘
                continue
            meta["sd%s" % chr(97 + i)] = {"type": "ssd", "model": root}
    _WIN_DISK_META.clear()
    _WIN_DISK_META.update(meta)
    _WIN_DISK_TS[0] = now


def win_disk_names():
    win_refresh_disks()
    return sorted(_WIN_DISK_META)


_WIN_MEM_TYPE = {20: "DDR", 21: "DDR2", 24: "DDR3", 26: "DDR4", 27: "LPDDR4",
                 28: "LPDDR4X", 34: "DDR5", 35: "LPDDR5"}
_WIN_MEM_FORM = {8: ("dimm", "台式机 DIMM"), 12: ("sodimm", "笔记本 SO-DIMM"),
                 13: ("sodimm", "笔记本 SO-DIMM")}


def win_mem_modules():
    """每根内存的真实参数（容量/速率/代际/颗粒型号），取不到返回 []。

    Windows 没有 /sys/firmware/dmi，但 Win32_PhysicalMemory 就是 SMBIOS Type 17
    的等价物，字段含义与 mem_modules() 一致，因此可直接喂给 MemPower。
    """
    if "mem_mods" in _WIN_CACHE:
        return _WIN_CACHE["mem_mods"]
    data = _ps_json("Get-CimInstance Win32_PhysicalMemory | Select-Object DeviceLocator,"
                    "Capacity,Speed,ConfiguredClockSpeed,SMBIOSMemoryType,FormFactor,"
                    "Manufacturer,PartNumber,ConfiguredVoltage | ConvertTo-Json -Compress")
    if isinstance(data, dict):
        data = [data]
    mods = []
    if isinstance(data, list):
        for it in data:
            if not isinstance(it, dict):
                continue
            try:
                mb = int(it.get("Capacity") or 0) // 1048576
            except (TypeError, ValueError):
                mb = 0
            if mb <= 0:
                continue
            try:
                code = int(it.get("SMBIOSMemoryType") or 0)
            except (TypeError, ValueError):
                code = 0
            label = _WIN_MEM_TYPE.get(code, "DDR4")
            form, form_label = _WIN_MEM_FORM.get(int(it.get("FormFactor") or 0),
                                                 ("unknown", "形态未知"))
            try:
                mv = int(it.get("ConfiguredVoltage") or 0)
            except (TypeError, ValueError):
                mv = 0
            volt = round(mv / 1000.0, 2) if 1000 <= mv <= 2000 else 0.0
            speed = int(it.get("Speed") or 0)
            try:
                clk = int(it.get("ConfiguredClockSpeed") or 0)
            except (TypeError, ValueError):
                clk = 0
            mods.append({
                "slot": str(it.get("DeviceLocator") or "DIMM ?").strip(),
                "channel": "",
                "mb": mb,
                "type": label,
                "form": form,
                "form_label": form_label,
                "speed": speed,
                # 实际运行频率（BIOS 按 JEDEC 档位协商出来的，可能低于额定）：
                # 前端「频率」一行展示这个值，额定值留在 tooltip 里
                "clk": clk if clk > 0 else speed,
                "volt": volt,
                "part": str(it.get("PartNumber") or "").strip(),
                "mfr": str(it.get("Manufacturer") or "").strip(),
            })
    _WIN_CACHE["mem_mods"] = mods
    return mods


def load_conf():
    conf = dict(DEFAULT_CONF)
    raw = read_text(CONF_PATH, "")
    if raw:
        try:
            conf.update(json.loads(raw))
        except ValueError:
            print("[warn] config.json 不是合法 JSON，已使用默认配置", file=sys.stderr)
    return conf


# --------------------------------------------------------------------------
# CPU
# --------------------------------------------------------------------------
def read_cpu_stat():
    """返回 (busy, total)：Linux 为 jiffies，Windows 为 100ns。"""
    if IS_WIN:
        return win_cpu_times()
    for line in read_text("/proc/stat", "").splitlines():
        if line.startswith("cpu "):
            parts = line.split()[1:]
            try:
                vals = [int(x) for x in parts]
            except ValueError:
                return 0, 0
            if len(vals) < 4:
                return 0, 0
            idle = vals[3] + (vals[4] if len(vals) > 4 else 0)   # idle + iowait
            total = sum(vals[:8])
            return total - idle, total
    return 0, 0


def cpu_model_name():
    if IS_WIN:
        return win_cpu_name()
    for line in read_text("/proc/cpuinfo", "").splitlines():
        low = line.lower()
        if low.startswith("model name") or low.startswith("hardware"):
            return line.split(":", 1)[1].strip()
    for line in read_text("/proc/cpuinfo", "").splitlines():
        if line.lower().startswith("model"):
            return line.split(":", 1)[1].strip()
    return "Unknown CPU"


def clean_cpu_name(name):
    """去掉 CPU 型号里的核显标识。

    /proc/cpuinfo 在 APU 上会写成
        AMD Ryzen 9 7940HS w/ Radeon 780M Graphics
    副屏空间有限，且 CPU 卡不该出现显卡型号，这里统一裁掉
    "w/ ..." / "with ..." 之后的部分，另加两条兜底规则。
    """
    s = (name or "").strip()
    if not s:
        return "Unknown CPU"
    s = re.sub(r"\s+(?:w/|with)\s+.*$", "", s, flags=re.I)
    s = re.sub(r"\s+(?:AMD\s+)?Radeon(?:\s+\w+)*\s+Graphics.*$", "", s, flags=re.I)
    s = re.sub(r"\s+\d+-Core\s+Processor$", "", s, flags=re.I)   # "8-Core Processor"
    s = re.sub(r"\s+CPU\s*$", "", s, flags=re.I)                 # 结尾冗余的 "CPU"
    s = re.sub(r"\s{2,}", " ", s).strip(" ,-/")
    return s or "Unknown CPU"


def cpu_threads():
    n = 0
    for line in read_text("/proc/cpuinfo", "").splitlines():
        if line.lower().startswith("processor"):
            n += 1
    return n or (os.cpu_count() or 0)


def cpu_cores():
    """物理核心数。

    取值顺序：
      Windows —— GetLogicalProcessorInformationEx（P 核与 E 核都算物理核）
      ARM     —— 无 `cpu cores`/`core id`，且没有 SMT，直接按线程数计
      x86     —— /proc/cpuinfo 的 `cpu cores`，其次 (physical id, core id) 去重
    """
    if IS_WIN:
        return win_phys_cores()
    text = read_text("/proc/cpuinfo", "")
    for line in text.splitlines():
        if line.lower().startswith("cpu cores"):
            try:
                n = int(line.split(":", 1)[1].strip())
                if n > 0:
                    return n
            except (IndexError, ValueError):
                pass
    seen = set()
    phys = "0"
    for line in text.splitlines():
        k, _, v = line.partition(":")
        k = k.strip().lower()
        if k == "physical id":
            phys = v.strip()
        elif k == "core id":
            seen.add((phys, v.strip()))
    if seen:
        return len(seen)
    t = cpu_threads()
    if IS_ARM:
        return t                     # ARM 无超线程：线程数即核心数
    return t // 2 if t else 0


def cpu_freq_mhz():
    """当前平均主频（MHz）。1s 缓存：每帧要读全部核心，缓存后多客户端共享一次。"""
    return _CPU_FREQ.get(_cpu_freq_read)


def _cpu_freq_read():
    if IS_WIN:
        return win_freq_mhz()
    vals = []
    for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
        v = read_int(p)
        if v:
            vals.append(v)
    if not vals:
        return None
    return int(round(sum(vals) / len(vals) / 1000.0))


_HWMON_DIRS = _Memo(5.0)      # hwmon 目录极少增删，5s 内复用同一份列表
_HWMON_NAMED = _Memo(5.0)     # name 映射同样缓存，省掉每帧重复读 name 文件
_CPU_TEMP = _Memo(1.0)        # 温度/主频/meminfo 按秒缓存，多客户端共享
_CPU_FREQ = _Memo(1.0)
_MEM_INFO = _Memo(1.0)
_UPTIME = _Memo(1.0)


def list_hwmon_dirs():
    """所有 hwmon 目录（按名字排序）。原先 4 处各自 glob，这里统一并加缓存。"""
    return _HWMON_DIRS.get(lambda: sorted(glob.glob("/sys/class/hwmon/hwmon[0-9]*")))


def hwmon_named():
    """[(name, dir)]：name 已小写化。顺序与逐次读目录名排序一致。"""
    def scan():
        out = []
        for d in list_hwmon_dirs():
            out.append((read_text(os.path.join(d, "name"), "").strip().lower(), d))
        return out
    return _HWMON_NAMED.get(scan)


def find_hwmon(names):
    """在 /sys/class/hwmon/hwmon* 里按 name 匹配，返回目录路径。"""
    for name, d in hwmon_named():
        if name in names:
            return d
    return None


# --------------------------------------------------------------------------
# CPU 风扇转速
# --------------------------------------------------------------------------
# 取数顺序：config.fan_path → config.fan_cmd → hwmon 里的 fan*_input → 铭凡 EC 邮箱。
# 每个来源都可能不存在（迷你主机常把风扇挂在 EC 上，标准 hwmon 里看不到），
# 全都读不到就返回 None，页面显示「—」，绝不影响其它指标。
FAN_CACHE = {"ts": 0.0, "rpm": None, "src": ""}
_FAN_EC_BLOCK = [0.0]        # EC 读不通时静默 60s，避免每秒撞一次权限错误
FAN_HWMON_PREF = ("it87", "nct6775", "nct6776", "nct6683", "nct6687", "f71882fg",
                  "asus_atk0110", "asus_wmi_sensors", "k10temp", "zenpower")
# 4.37：显卡驱动自己注册的 hwmon 也有 fan1_input（测试盒的 amdgpu 就是），扫 CPU 风扇时
# 必须跳过，否则会把显卡风扇当成 CPU 风扇。显卡风扇另走 gpu_fan_rpm()。
FAN_HWMON_SKIP = ("amdgpu", "radeon", "nouveau", "nvidia", "i915", "xe")
# 实现了 0x6C/0x68 传感器邮箱的机型（主板型号，小写）。其它板子一律不碰这两个口。
FAN_EC_BOARDS = {"a5wsp"}


def _fan_from_file(path):
    if not path:
        return None
    rpm = read_int(path)
    if rpm and 0 < rpm < 20000:
        return rpm, "file:" + os.path.basename(path)
    return None


def _fan_from_cmd(cmd):
    if not cmd:
        return None
    try:
        out = subprocess.run(cmd, shell=True, timeout=2.0,
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    except Exception:                            # noqa: BLE001
        return None
    m = re.search(rb"(\d{2,5})", out or b"")
    if not m:
        return None
    rpm = int(m.group(1))
    return (rpm, "cmd") if 0 < rpm < 20000 else None


def _fan_from_hwmon():
    """扫所有 hwmon 的 fan*_input。优先名字/label 里带 cpu 的，其次常见 SuperIO。

    显卡的 hwmon（FAN_HWMON_SKIP）一律跳过：它的 fan1 是显卡自己的风扇。
    """
    best = None
    for name, d in hwmon_named():          # 复用 5s 缓存的目录+名字，省掉重复 glob
        if name.startswith(FAN_HWMON_SKIP):
            continue
        for f in sorted(glob.glob(os.path.join(d, "fan*_input"))):
            rpm = read_int(f)
            if not rpm or rpm <= 0:
                continue
            label = read_text(f[:-len("_input")] + "_label", "").strip()
            hay = (name + " " + label).lower()
            score = 0
            if "cpu" in hay:
                score += 4
            if name in FAN_HWMON_PREF:
                score += 3
            if os.path.basename(f) == "fan1_input":
                score += 1
            if best is None or score > best[0]:
                best = (score, rpm, "hwmon:%s/%s%s" % (
                    name or "?", os.path.basename(f), (" " + label) if label else ""))
    return (best[1], best[2]) if best else None


def _fan_from_minisforum_ec():
    """铭凡(Minisforum)/MS-A1 这类机器：CPU 风扇挂在 EC 的邮箱寄存器上。

    CMD 端口 0x6C、DATA 端口 0x68；先写 0xDD 选「风扇/温度」页，再写子命令：
      0x18 风扇1 低字节 / 0x19 高字节（CPU 风扇）
      0x16/0x17 风扇2、0x14/0x15 风扇3，0x20 CPU DTS 温度
    只读、不改任何控制寄存器。内核 lockdown=integrity 会禁掉 /dev/port，
    此时直接返回 None（不反复重试）。

    只在确认实现了这套邮箱的机型上尝试：0x6C/0x68 落在 i8042 键盘控制器窗口里，
    在别的板子上写这两个口可能干扰键盘/EC（实测 UM790 Pro / F7BSC 这两个口
    不译码，读回 0xFF，EC 里也没有转速寄存器），所以按 DMI 白名单放行。
    """
    board = read_text("/sys/class/dmi/id/board_name", "").strip().lower()
    product = read_text("/sys/class/dmi/id/product_name", "").strip().lower()
    if board not in FAN_EC_BOARDS and "ms-a1" not in product:
        return None
    if time.time() < _FAN_EC_BLOCK[0]:
        return None
    try:
        fd = os.open("/dev/port", os.O_RDWR)
    except OSError:
        _FAN_EC_BLOCK[0] = time.time() + 60.0
        return None
    try:
        def wr(port, val):
            os.lseek(fd, port, os.SEEK_SET)
            os.write(fd, bytes((val & 0xFF,)))

        def rd(port):
            os.lseek(fd, port, os.SEEK_SET)
            return os.read(fd, 1)[0]

        def ec_reg(sub):
            wr(0x6C, 0xDD)
            time.sleep(0.002)
            wr(0x68, sub)
            time.sleep(0.004)
            return rd(0x68)

        rpm = (ec_reg(0x19) << 8) | ec_reg(0x18)
        return (rpm, "ec:cpu-fan1") if 0 < rpm < 20000 else None
    except OSError:
        _FAN_EC_BLOCK[0] = time.time() + 60.0
        return None
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def read_fan_rpm():
    """返回 (rpm, 来源)；读不到返回 (None, "")。2 秒缓存，避免每秒重复扫盘。"""
    if IS_WIN:
        # Windows 用户态读不到主板风扇（Win32_Fan 是空集，转速要经 Super I/O /
        # EC 端口直读，必须内核驱动）。只有机器上恰好跑着 LibreHardwareMonitor
        # 或 AIDA64（且开了共享输出）时才拿得到，否则如实返回空。
        b = _sensor_bundle()
        fan = b.get("fan") or {}
        rpm = fan.get("rpm")
        if rpm is not None:
            # 来源只标通道名（lhm / aida64），完整传感器路径在 /api/sensors 里
            return rpm, "windows:" + (b.get("bridge_provider") or "sensor")
        return None, ""
    now = time.time()
    if FAN_CACHE["ts"] and now - FAN_CACHE["ts"] < 2.0:
        return FAN_CACHE["rpm"], FAN_CACHE["src"]
    hit = (_fan_from_file(CONF.get("fan_path") if CONF else "")
           or _fan_from_cmd(CONF.get("fan_cmd") if CONF else "")
           or _fan_from_hwmon()
           or _fan_from_minisforum_ec())
    FAN_CACHE.update(ts=now, rpm=hit[0] if hit else None, src=hit[1] if hit else "")
    return FAN_CACHE["rpm"], FAN_CACHE["src"]


# --------------------------------------------------------------------------
# 实时网速（4.5，移植自 LE.Monitor 1.1.5 的 network_rx / network_rate）
# --------------------------------------------------------------------------
# 口径与 1.1.5 一致：只算「接收」方向 —— 物理网口（eth* / en* / wl*）的 rx_bytes
# 两次读数求差 ÷ 时间，单位 Mbps（兆比特/秒）。lo、docker / veth、隧道、网桥等
# 虚拟口一律不算：流量最终都跑在物理口上，算了反而重复计数。
# 由采样线程每秒调一次（与 1.1.5 的 1 秒节拍相同），页面 1Hz 轮询即为实时。
NET_DEV_PATH = "/proc/net/dev"
NET_IF_PREFIX = ("eth", "en", "wl")
NET_STATE = {"prev": {}, "ts": 0.0, "mbps": None}


def net_rx_bytes(path=None):
    """各物理网口的接收字节累计值 {网口名: 字节}；读不到返回空 dict。"""
    try:
        with open(path or NET_DEV_PATH, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.read().splitlines()
    except (OSError, ValueError):
        return {}
    out = {}
    for line in lines:
        name, sep, stats = line.partition(":")
        name = name.strip()
        if not sep or not name.startswith(NET_IF_PREFIX):
            continue
        parts = stats.split()
        if parts:
            try:
                out[name] = int(parts[0])
            except ValueError:
                continue
    return out


def net_rate_mbps(prev, cur, elapsed):
    """接收速率 Mbps；没有可比的网口 / 时间间隔不合法返回 None。
    计数回绕或网卡重置（新值变小）的网口这一轮不计。"""
    if not prev or elapsed <= 0:
        return None
    deltas = [cur[n] - prev[n] for n in cur if n in prev and cur[n] >= prev[n]]
    if not deltas:
        return None
    return round(sum(deltas) * 8 / elapsed / 1e6, 1)


def read_net_mbps(path=None, now=None):
    """采样线程每 tick 调一次：读 /proc/net/dev，与上一拍求差。
    首拍只建基线（返回 None）；Windows 没有这个文件，恒为 None。"""
    if IS_WIN:
        return None
    now = time.monotonic() if now is None else now
    cur = net_rx_bytes(path)
    rate = net_rate_mbps(NET_STATE["prev"], cur, now - NET_STATE["ts"])
    NET_STATE.update(prev=cur, ts=now, mbps=rate)
    return rate


# --------------------------------------------------------------------------
# CPU 温度
# --------------------------------------------------------------------------
def cpu_temp_c():
    """CPU 温度（℃）。1s 缓存：每帧要遍历 hwmon 通道，缓存后多客户端共享一次。

    两条取数路径：
      1. hwmon —— k10temp / zenpower（AMD）、coretemp（Intel）、cpu_thermal（部分 ARM）
      2. thermal_zone —— Amlogic / Rockchip 这类 ARM SoC 通常不注册 hwmon，
         只在 /sys/class/thermal 下暴露 soc_thermal / cpu_thermal，必须回退到它
    两者都没有就返回 None，页面显示「—」，绝不影响其它指标。
    """
    return _CPU_TEMP.get(_cpu_temp_read)


# thermal_zone 的 type 优先级：SoC/CPU 热区最贴近「CPU 温度」
THERMAL_PREF = ("soc_thermal", "cpu_thermal", "cpu-thermal", "cpu0_thermal",
                "bigcore0_thermal", "littlecore_thermal", "cluster0_thermal")
THERMAL_SKIP = ("ddr", "gpu", "battery", "charge", "pmic", "wifi", "npu")


def _thermal_zone_temp():
    """从 /sys/class/thermal 取最像 CPU 的温度；没有可用热区返回 None。"""
    best = None
    for z in sorted(glob.glob("/sys/class/thermal/thermal_zone[0-9]*")):
        t = read_text(os.path.join(z, "type"), "").strip().lower()
        v = read_int(os.path.join(z, "temp"))
        if v is None or v == 0:
            continue
        if v > 1000:                       # 毫摄氏度
            v = v / 1000.0
        if not (-20.0 <= v <= 150.0):      # 明显异常（未标定/读错）
            continue
        if t in THERMAL_PREF:
            score = 3
        elif any(k in t for k in THERMAL_SKIP):
            score = 0
        elif "cpu" in t or "soc" in t:
            score = 2
        else:
            score = 1
        if score and (best is None or score > best[0]):
            best = (score, v)
    return round(best[1], 1) if best else None


def _cpu_temp_read():
    if IS_WIN:
        # Windows 没有标准的 CPU 温度接口：Tctl/Tdie 只能用 rdmsr 读，是特权指令。
        # 用户态只剩两条路，都实现在 sensors_win 里：
        #   1) 复用已运行的硬件监控程序（LHM 的 :8085 / AIDA64 共享内存）——真封装温度；
        #   2) ACPI 热区——固件温度，但只有**会随负载变化**的热区才被采用（活体检测），
        #      固件返回常量的主板（本机 TZ00 恒 27.85 ℃）一律判死，宁缺毋滥。
        b = _sensor_bundle()
        v = (b.get("cpu") or {}).get("temp_c")
        return v if isinstance(v, (int, float)) else None
    d = find_hwmon({"k10temp", "zenpower", "coretemp", "cpu_thermal", "soc_thermal"})
    if not d:
        return _thermal_zone_temp()
    # Zen4 上 temp1 即 Tctl；优先找 label 带 Tdie/Tccd 的通道
    best = read_int(os.path.join(d, "temp1_input"))
    for i in range(1, 6):
        label = read_text(os.path.join(d, "temp%d_label" % i), "").lower()
        if "tdie" in label or "tccd" in label:
            v = read_int(os.path.join(d, "temp%d_input" % i))
            if v:
                best = v
                break
    if best is None:
        return None
    return round(best / 1000.0, 1)


# --------------------------------------------------------------------------
# GPU（AMD amdgpu / Intel i915 / ARM Mali）
#
# x86：/sys/class/drm/cardN/device 下有 gpu_busy_percent、hwmon（温度/功耗）、
#      pp_dpm_sclk（频率），全部直读。
# ARM（Amlogic / Rockchip）：不注册 DRM card 节点，也没有 gpu_busy_percent。
#      Amlogic 的 CoreELEC 把 GPU 相关读数放在 /sys/class/mpgpu/：
#        cur_freq   —— 当前核心频率（MHz，ARM 盒子实测 800）
#        utilization/util_gl/util_cl —— 占用率（%）
#      温度没有 GPU 专用通道：先找 type 带 gpu/mali 的热区，没有就退回 SoC
#      热区（Amlogic 全片只有一颗温度传感器，CoreELEC 自带的 /usr/bin/gputemp
#      就是 cputemp 的软链，Kodi 的 System.GpuTemperature 读的也是它）。
#      型号从 Mali 驱动的 gpuinfo 取，例如 "Mali-G52 2 cores rp0 0x7212"。
# --------------------------------------------------------------------------
def _strip_0x(v):
    v = (v or "").strip().lower()
    return v[2:] if v.startswith("0x") else v


# 4.30：取消硬编码的 PCI 型号精确表 / 前缀表 —— 型号一律读系统：
#   ① Kodi 日志 GL_RENDERER：Mesa 自报，Kodi「系统信息」页 GPU 栏同款，简洁准确；
#   ② lspci -nn：系统自带 pci 数据库给商品名，按 PCI ID 精确匹配，多卡各读各的。
# 两者都读不到就给「厂商 + 核显/独显」大类，不再猜具体型号、不再显示裸 PCI ID。
LSPCI_CACHE = None          # None=未读；str=lspci -nn 全文（含 ""=读不到）


def _lspci_line(vendor, pid):
    """按 PCI ID 从 lspci -nn 里找这块卡那一行；读不到返回空串。

    LibreELEC 自带 lspci 及 pci 数据库，按 [vvvv:dddd] 精确匹配，双显卡机器
    不会把主渲染卡的名字安到另一块卡上。subprocess 进程内只调一次并缓存。
    """
    global LSPCI_CACHE
    if LSPCI_CACHE is None:
        try:
            import subprocess
            out = subprocess.check_output(
                ["lspci", "-nn"], stderr=subprocess.STDOUT, timeout=5)
            LSPCI_CACHE = out.decode("utf-8", "ignore") if isinstance(out, bytes) else str(out)
        except Exception:                     # noqa: BLE001
            LSPCI_CACHE = ""
    if not LSPCI_CACHE or not pid:
        return ""
    tag = "[%s:%s]" % (_strip_0x(vendor), _strip_0x(pid))
    for line in LSPCI_CACHE.splitlines():
        if tag.lower() in line.lower():
            return line
    return ""


def _lspci_model_name(vendor, pid):
    """从 lspci 行取系统识别的商品名，简化到「系列」级（用户：不用特别具体）。"""
    line = _lspci_line(vendor, pid)
    if not line:
        return ""
    inner = ""
    for b in re.findall(r"\[([^\]]*)\]", line):
        b = b.strip()
        # 跳过 class(0300)、PCI ID(vvvv:dddd)、厂商缩写(AMD/ATI)
        if re.fullmatch(r"[0-9a-fA-F]{4}", b):
            continue
        if re.fullmatch(r"[0-9a-fA-F]{4}:[0-9a-fA-F]{4}", b):
            continue
        if b.upper() in ("AMD/ATI", "AMD", "INTEL", "NVIDIA", "ATI"):
            continue
        inner = b
        break
    if not inner:
        body = line.split(": ", 1)[-1]
        body = re.sub(r"\[[^\]]*\]|\(rev[^)]*\)", "", body).strip()
        inner = body
    # 多型号共享一个 ID（如 RX 470/480/.../580/...）→ 退到系列级
    if "/" in inner:
        sm = re.search(r"\b(Radeon\s+RX|Radeon|GeForce\s+\w+|Arc|Iris\s+Xe|UHD\s+Graphics)",
                       inner, re.I)
        return (sm.group(1) if sm else inner.split("/")[0].strip()) + " 系列"
    return inner


# 4.29：Kodi 日志里的 GL_RENDERER —— Mesa 自己上报的显卡商品名。
# LibreELEC / CoreELEC 的 kodi.log 启动阶段都有这么一行（Kodi「系统信息」页
# GPU 一栏就是读它）：
#     GL_RENDERER = AMD Radeon RX 580 Series (radeonsi, polaris10, ACO, DRM 3.64)
# 比 sysfs 的 PCI device id 准 —— RX 5500 的 731f 曾被旧前缀表误认成「RX 6000 系列」
# （用户 2026-12-15 反馈实锤）。4.30 起它是型号首选来源，读不到才问 lspci。
KODI_LOG_PATH = "/storage/.kodi/temp/kodi.log"   # 测试里换成本地样本日志
GL_NAME_CACHE = None       # None=未读；""=读过但没有可用型号；否则=型号名
_GL_NAME_JUNK = ("llvmpipe", "softpipe", "swrast", "offscreen",
                 "microsoft basic", "generic render", "virtio")


def _gl_renderer_name():
    """从 Kodi 日志的 GL_RENDERER 行取 Mesa 自报的显卡商品名。

    只取括号前的主名（去掉「(radeonsi, navi14, ACO, DRM …)」驱动细节）；软件
    渲染 / 占位名不算。进程内只读一次并缓存。读不到返回空串。
    """
    global GL_NAME_CACHE
    if GL_NAME_CACHE is not None:
        return GL_NAME_CACHE
    name = ""
    try:
        with open(KODI_LOG_PATH, "r") as f:
            for line in f:
                m = re.search(r"GL_RENDERER\s*[=:]\s*(.+)", line)
                if not m:
                    continue
                raw = m.group(1).strip()
                # 去掉末尾的驱动细节括号「(radeonsi, navi14, ACO, DRM 3.57 …)」。
                # 不能按第一个左括号切 —— Intel 型号自带「Intel(R)」，切了只剩 Intel。
                # 驱动括号里必有 radeonsi/navi/DRM/ACO/LLVM/gbm/dg2 等标记，按它定位。
                dm = re.search(r"\s*\((?:radeonsi|navi|gfx\d|dg2|adlp|tgl|drm|aco|llvm|"
                               r"mesa|intel|amd|nvidia|geforce|arc|v3d|vc4|panfrost|"
                               r"etnaviv|lima|softpipe|llvmpipe|virtio|zink)",
                               raw, re.I)
                if dm:
                    raw = raw[:dm.start()].strip()
                low = raw.lower()
                if raw and not any(j in low for j in _GL_NAME_JUNK):
                    name = raw
                break
    except (OSError, IOError, ValueError):
        name = ""
    GL_NAME_CACHE = name
    return name


def _gl_name_vendor_ok(gl, vendor):
    """GL 自报名里若出现别的厂商标志，就判为与这块卡不符（多卡防串）。"""
    if not gl:
        return False
    low = gl.lower()
    if vendor == GPU_VENDOR_INTEL:
        return not any(x in low for x in ("radeon", "amd", "nvidia", "geforce"))
    if vendor == GPU_VENDOR_AMD:
        return not any(x in low for x in ("intel", "nvidia", "geforce", "arc"))
    if vendor == GPU_VENDOR_NVIDIA:
        return not any(x in low for x in ("intel", "radeon", "amd", "arc"))
    return False


MALI_INFO = "/sys/class/misc/mali0/device/gpuinfo"


def mali_gpu_name():
    """从 Mali 内核驱动的 gpuinfo 取型号，取不到返回空串。

    常见内容：`Mali-G52 2 cores r0p0 0x7212`、`Mali-G31 r0p0 0x8000`。
    只保留「型号 + 核数」，后面的 revision / id 对副屏没用。
    """
    txt = read_text(MALI_INFO, "").strip()
    if not txt:
        return ""
    m = re.match(r"(Mali-[A-Za-z0-9]+(?:\s+\d+\s+cores?)?)", txt)
    if m:
        return m.group(1)
    return txt.splitlines()[0][:32]


MPGPU_ROOT = "/sys/class/mpgpu"
MPGPU_UTIL = os.path.join(MPGPU_ROOT, "utilization")
MPGPU_FREQ = os.path.join(MPGPU_ROOT, "cur_freq")

# 读数来源标注（只做诊断与「温度到底是谁的」判断，随 /api/metrics 下发）
GPU_USAGE_SRC = ""
GPU_TEMP_SRC = ""
GPU_THERMAL_HINTS = ("gpu", "mali")
GPU_THERMAL_GLOB = "/sys/class/thermal/thermal_zone[0-9]*"   # 测试里换成本地目录


def mpgpu_util():
    """Amlogic GPU 占用率（1~100）；读不到 / 值为 0 一律 None。

    ARM 盒子实测（2026-12-05）：/sys/class/mpgpu/utilization 恒为 0 —— 播 4K 片、
    滚动设置界面、翻页都不变，而同机 GUI 确系 Mali 渲染（GL_RENDERER =
    Mali-G52）、频率锁在 800MHz。也就是说这个计数在本版内核上根本没更新，
    「0」与「计数不更新」无法区分，所以 0 不作数（显 —），只有真读到 >0
    才当作占用率 —— 绝不用一个恒 0 的节点谎报「GPU 空闲」。
    """
    global GPU_USAGE_SRC
    if not os.path.isdir(MPGPU_ROOT):
        return None
    v = read_int(MPGPU_UTIL)
    if v is None or not 1 <= v <= 100:
        return None
    GPU_USAGE_SRC = "mpgpu"
    return v


def gpu_temp_arm():
    """ARM 盒子 GPU 温度：GPU 专用热区优先，其次 SoC 热区。

    Amlogic 全片只有一颗温度传感器（thermal_zone0 = soc_thermal），
    CoreELEC 的 /usr/bin/gputemp 就是 cputemp 的软链，Kodi 的
    System.GpuTemperature 读的也是它，所以退回 SoC 时把来源标成 soc，
    页面上写成「SoC 38°C」，不冒充独立 GPU 传感器。
    """
    global GPU_TEMP_SRC
    soc = None
    for z in sorted(glob.glob(GPU_THERMAL_GLOB)):
        kind = read_text(os.path.join(z, "type"), "").strip().lower()
        v = read_int(os.path.join(z, "temp"))
        if v is None or v == 0:             # 0 表示未标定/读失败，不是 0℃
            continue
        if v > 1000:                        # 内核温度节点是毫摄氏度
            v = v / 1000.0
        if not (0.0 <= v <= 150.0):         # 未标定 / 读错的节点一律丢弃
            continue
        if any(k in kind for k in GPU_THERMAL_HINTS):
            GPU_TEMP_SRC = "thermal"
            return int(round(v))
        if soc is None and ("soc" in kind or "cpu" in kind):
            soc = int(round(v))
    if soc is not None:
        GPU_TEMP_SRC = "soc"
        return soc
    return None


def gpu_extra_arm():
    """ARM：(温度, 频率 MHz, 封装功耗)。功耗没有可选来源，如实给 None。"""
    temp = gpu_temp_arm()
    freq = read_int(MPGPU_FREQ)
    if freq is not None and not 0 < freq <= 5000:
        freq = None
    return temp, freq, None


GPU_VENDOR_AMD = "0x1002"
GPU_VENDOR_INTEL = "0x8086"
GPU_VENDOR_NVIDIA = "0x10de"
DRM_CARD_ROOT = "/sys/class/drm"          # 测试里换成本地目录


def gpu_vendor(dev):
    """显卡 PCI 厂商 ID（小写，如 0x1002 / 0x8086），取不到返回空串。"""
    if not dev:
        return ""
    return read_text(os.path.join(dev, "vendor"), "").strip().lower()


def _card_no(dev):
    """cardN 的 N（按数字比大小，card10 排在 card9 之后）；不是 cardN 返回 -1。
    card0-HDMI-A-1 这类输出接口目录不算显卡。"""
    m = re.fullmatch(r"card(\d+)", os.path.basename(os.path.dirname(dev)))
    return int(m.group(1)) if m else -1


def pci_device_id(dev):
    """显卡的 PCI 设备号（小写 4 位十六进制，如 15bf、56a0）；取不到返回空串。"""
    if not dev:
        return ""
    v = read_text(os.path.join(dev, "device"), "").strip().lower()
    if v.startswith("0x"):
        v = v[2:]
    if not re.fullmatch(r"[0-9a-f]{1,4}", v):
        return pci_id(dev)
    return v.zfill(4)


# 核显 / 独显怎么分（4.6）。内核的 sysfs 里没有「这块是不是独显」的现成标记，只能按
# PCI 设备号段认；认不出号段的卡一律当「不是独显」—— 宁可不认，也不乱认。
# 选卡规则已经改回「主显卡优先」（见 find_gpu_device），这张表现在只管取名：独显不跟着
# APU 的 CPU 型号叫成核显，Intel 独显不叫「核显」。
#   AMD：核显只出现在 APU 上，设备号集中在两段里（Kaveri 13xx；Raven / Phoenix /
#        Renoir / Rembrandt / Strix 15xx–19xx；更老的 Llano / Trinity / Carrizo 96xx–99xx），
#        段外的 AMD 显卡都是独显（Radeon RX / Vega / Fury，66xx–75xx 一带）。
#   Intel：酷睿各代核显的号段很零散，没法反过来排，只列独显的号段 ——
#          DG1 49xx、Arc Alchemist 56xx、Arc Battlemage E6xx。
#   NVIDIA：现在的平台上没有核显产品，一律当独显。
AMD_IGPU_RANGES = ((0x1300, 0x1fff), (0x9600, 0x99ff))
INTEL_DGPU_RANGES = ((0x4900, 0x490f), (0x5600, 0x56ff), (0xe600, 0xe6ff))


def gpu_discrete(dev, vendor=""):
    """这块显卡是不是独显（判断依据见上面的号段表）；认不出的返回 False。"""
    vendor = vendor or gpu_vendor(dev)
    if vendor == GPU_VENDOR_NVIDIA:
        return True
    pid = pci_device_id(dev)
    if not pid:
        return False
    n = int(pid, 16)
    if vendor == GPU_VENDOR_AMD:
        return not any(lo <= n <= hi for lo, hi in AMD_IGPU_RANGES)
    if vendor == GPU_VENDOR_INTEL:
        return any(lo <= n <= hi for lo, hi in INTEL_DGPU_RANGES)
    return False


def _boot_vga(dev):
    return read_int(os.path.join(dev, "boot_vga")) == 1


def drm_cards():
    """机器上全部 DRM 显卡：[(sysfs 设备目录, PCI 厂商号)]，按 card 序号排。"""
    out = []
    for dev in glob.glob(os.path.join(DRM_CARD_ROOT, "card[0-9]*", "device")):
        if _card_no(dev) >= 0:
            out.append((dev, gpu_vendor(dev)))
    out.sort(key=lambda c: _card_no(c[0]))
    return out


def find_gpu_device():
    """返回要显示的那块显卡的 sysfs 目录（取不到返回 None）。

    「主卡优先」——用户 2026-12-14 澄清：主卡 = 接显示设备的那块卡，也就是
    正在输出/解码的那块，不是「某厂商优先」。boot_vga=1 正是内核标记的这块卡，
    稳定不漂移（不采用 gfx 活跃度，那会在播放/空闲间跳变）。

    4.5 移植 LE.Monitor 1.1.5；4.6 曾按「独显优先」改过一版，用户 2026-12-09
    说那是误解改回主卡优先；4.23 再把「主卡」从误读的「AMD 厂商优先」纠正为
    「接显示设备的卡优先」：
      1. 先找 boot_vga=1 的卡（任意厂商）—— 接显示器/正在输出的那块；
      2. 没有 boot_vga 标记时按厂商兜底：NVIDIA > AMD > Intel；
      3. 再否则任意 cardN（各项读数走「不支持」分支，不报错）。
    单卡机器结果与旧版一致。核显接显示器、独显只做计算时显示核显，
    与「接显示设备优先」的口径一致。"""
    cards = drm_cards()
    # 1. 接显示设备的卡（boot_vga=1）优先，不分厂商
    for dev, vendor in cards:
        if _boot_vga(dev):
            return dev
    # 2. 没有明确的 boot_vga 时才按厂商兜底
    for want in (GPU_VENDOR_NVIDIA, GPU_VENDOR_AMD, GPU_VENDOR_INTEL):
        for dev, vendor in cards:
            if vendor == want:
                return dev
    # 3. 任意卡
    for dev, _vendor in cards:
        return dev
    for dev in ("/sys/class/drm/card0/device", "/sys/class/drm/card1/device"):
        if os.path.isdir(dev):
            return dev
    return None


# --------------------------------------------------------------------------
# DRM 引擎计数（4.5，移植自 LE.Monitor 1.1.5 的 gpu_counters / busy）
#
# i915 从来没有 gpu_busy_percent，老内核的 amdgpu 也没有 —— 整卡占用率读不到时，
# 改看 Kodi 自己这个进程用了多少 GPU：内核 5.19 起在每个 DRM fd 的 fdinfo 里
# 记各引擎的忙碌纳秒数（drm-engine-render / gfx / video / vcn_dec …），
# 两次读数求差 ÷ 时间 = 占用率。同一 fd 被 Kodi 多线程复制成好几份时取最大值，
# 不重复累加。
# --------------------------------------------------------------------------
KODI_COMM = ("kodi.bin", "kodi")
PROC_COMM_GLOB = "/proc/[0-9]*/comm"       # 测试里换成本地目录
DRM_RENDER_ENGINES = {"i915": ("render",), "amdgpu": ("gfx",)}
DRM_DECODE_ENGINES = {"i915": ("video",), "amdgpu": ("dec", "vcn_dec")}
DRM_STATE = {"counters": {}, "ts": 0.0, "render": None, "decode": None, "slot": ""}


def drm_update(now=None, slot=""):
    """读一遍 Kodi 进程的 DRM 引擎计数，算这一拍的 (渲染占用 %, 解码占用 %)。
    slot 是要显示的那块显卡的 PCI 槽位（4.6）：核显 + 独显的机器上，Kodi 同时开着
    两个 DRM 设备，只算选中那一块的引擎，不把两块加在一起；空串 = 不分卡，全算。
    没有可比数据（ARM 盒子、Kodi 没开、内核太老）时对应项为 None。"""
    now = time.monotonic() if now is None else now
    counters = {}
    for comm_path in glob.glob(PROC_COMM_GLOB):
        if read_text(comm_path, "") not in KODI_COMM:
            continue
        for fd in glob.glob(os.path.join(os.path.dirname(comm_path), "fdinfo", "*")):
            data = read_text(fd, "")
            driver = re.search(r"^drm-driver:[ \t]*(\w+)[ \t]*$", data, re.M)
            client = re.search(r"^drm-client-id:\s*(\d+)", data, re.M)
            if not driver or not client:
                continue
            pdev = re.search(r"^drm-pdev:[ \t]*(\S+)", data, re.M)
            for engine, value in re.findall(r"^drm-engine-([\w.-]+):[ \t]*(\d+) ns\b", data, re.M):
                key = (driver.group(1), pdev.group(1) if pdev else "", client.group(1), engine)
                counters[key] = max(counters.get(key, 0), int(value))
    prev, elapsed = DRM_STATE["counters"], now - DRM_STATE["ts"]
    render = decode = None
    if prev and elapsed > 0:
        # 内核 6.2 起才在 fdinfo 里写 drm-pdev；老内核没有这一行就分不出卡，只能全算
        if not any(key[1] for key in counters):
            slot = ""

        def busy(table):
            deltas = [value - prev[key] for key, value in counters.items()
                      if key in prev and value >= prev[key]
                      and (not slot or key[1] == slot)
                      and re.sub(r"[_.-]?\d+$", "", key[3]) in table.get(key[0], ())]
            return round(min(100.0, sum(deltas) / elapsed / 1e7), 1) if deltas else None
        render = busy(DRM_RENDER_ENGINES)
        decode = busy(DRM_DECODE_ENGINES)
    DRM_STATE.update(counters=counters, ts=now, render=render, decode=decode)
    return render, decode


def drm_busy(dev=None):
    """(渲染占用 %, 解码占用 %)，带 0.5 秒缓存：采样线程每秒只扫一遍 /proc。
    dev = 要显示的那块显卡，只算它自己的引擎（认不出 PCI 槽位就全算）。"""
    now = time.monotonic()
    slot = pci_slot(dev) if dev else ""
    if (not DRM_STATE["ts"] or now - DRM_STATE["ts"] >= 0.5
            or DRM_STATE["slot"] != slot):          # 换了要显示的卡：按新卡重算
        drm_update(now, slot)
        DRM_STATE["slot"] = slot
    return DRM_STATE["render"], DRM_STATE["decode"]


# --------------------------------------------------------------------------
# NVIDIA（4.5，移植自 LE.Monitor 1.1.5）
#
# NVIDIA 专有驱动不挂 gpu_busy_percent / pp_dpm_sclk，hwmon 也只有部分机型才有，
# 所以 4.4 在 NVIDIA 机器上只剩一行「NVIDIA GPU (10de:xxxx)」加几个「—」。
# 真正的读数在 NVML（libnvidia-ml.so.1）里：型号 / 占用率 / 温度 / 频率 / 功耗 / 显存。
# NVML 用不了（nouveau、库里缺符号）时退 nvidia-smi，再退 hwmon；每一档都可能缺席，
# 缺的那一项照旧给 None，不编数。
# --------------------------------------------------------------------------
NVML_LIB = "libnvidia-ml.so.1"
NVML_UNAVAILABLE = 0x7FFFFFFF         # NVML_VALUE_NOT_AVAILABLE：驱动没给这一项
NVIDIA_INFO_ROOT = "/proc/driver/nvidia/gpus"
NVML_SMI_FIELDS = {"usage": "utilization.gpu", "freq": "clocks.current.graphics",
                   "temp": "temperature.gpu", "power": "power.draw"}
_nvml = {"lib": None, "handle": None, "slot": "", "retry": 0.0,
         "smi": ({}, 0.0), "cache": ({}, "")}


def pci_slot(dev):
    """显卡的 PCI 槽位名（0000:01:00.0 这种，NVML 按它找设备）；取不到返回空串。"""
    if not dev:
        return ""
    try:
        name = os.path.basename(os.path.realpath(dev))
    except (OSError, ValueError):
        name = ""
    if re.fullmatch(r"[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", name):
        return name.lower()
    for line in read_text(os.path.join(dev, "uevent"), "").splitlines():
        if line.startswith("PCI_SLOT_NAME="):
            return line.split("=", 1)[1].strip().lower()
    return ""


def _nvml_open(slot):
    """取 (NVML 库, 设备句柄)；库加载不了 / 没有这块设备时返回 None，30 秒内不再重试。"""
    if _nvml["lib"] is not None and _nvml["slot"] == slot:
        return _nvml["lib"], _nvml["handle"]
    now = time.monotonic()
    if now < _nvml["retry"]:
        return None
    _nvml["retry"] = now + 30.0
    try:
        import ctypes
        lib = ctypes.CDLL(NVML_LIB)
        if lib.nvmlInit_v2() != 0:
            return None
        lookup = (getattr(lib, "nvmlDeviceGetHandleByPciBusId_v2", None)
                  or lib.nvmlDeviceGetHandleByPciBusId)
        lookup.argtypes = [ctypes.c_char_p, ctypes.POINTER(ctypes.c_void_p)]
        lookup.restype = ctypes.c_int
        handle = ctypes.c_void_p()
        if lookup(slot.encode("ascii"), ctypes.byref(handle)) != 0:
            return None
    except (OSError, AttributeError, ValueError):
        return None
    _nvml.update(lib=lib, handle=handle, slot=slot)
    return lib, handle


_nvml_types = {}


def _nvml_structs():
    """NVML 的两个入参结构（惰性建：ctypes 不可用的平台永远走不到这里）。
    nvmlMemory_t 只列前三个字段 —— 新驱动的 v2 结构在后面多两项 reserved，
    v1 入口只填前三项，按短结构传参在所有驱动版本上都成立。"""
    if not _nvml_types:
        import ctypes

        class Utilization(ctypes.Structure):
            _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]

        class Memory(ctypes.Structure):
            _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong),
                        ("used", ctypes.c_ulonglong)]
        _nvml_types.update(util=Utilization, mem=Memory)
    return _nvml_types


def _nvml_query(slot):
    """问 NVML 要读数；每一项都可能缺席。NVML 用不了返回 None。"""
    conn = _nvml_open(slot)
    if conn is None:
        return None
    import ctypes
    lib, handle = conn
    types = _nvml_structs()
    out = {}

    def call(name, *args):
        fn = getattr(lib, name, None)              # 老库缺某个符号就当这一项没有
        return fn(*args) if fn is not None else -1

    buf = ctypes.create_string_buffer(96)
    if call("nvmlDeviceGetName", handle, buf, ctypes.c_uint(len(buf))) == 0 and buf.value:
        out["name"] = buf.value.decode("utf-8", "replace").strip()
    util = types["util"]()
    if call("nvmlDeviceGetUtilizationRates", handle, ctypes.byref(util)) == 0 and util.gpu <= 100:
        out["usage"] = int(util.gpu)
    val, period = ctypes.c_uint(), ctypes.c_uint()
    if (call("nvmlDeviceGetDecoderUtilization", handle, ctypes.byref(val), ctypes.byref(period)) == 0
            and val.value <= 100):
        out["decode"] = int(val.value)
    if call("nvmlDeviceGetClockInfo", handle, ctypes.c_uint(0), ctypes.byref(val)) == 0 \
            and val.value != NVML_UNAVAILABLE:
        out["freq"] = int(val.value)
    if call("nvmlDeviceGetTemperature", handle, ctypes.c_uint(0), ctypes.byref(val)) == 0:
        out["temp"] = int(val.value)
    if call("nvmlDeviceGetPowerUsage", handle, ctypes.byref(val)) == 0 \
            and val.value != NVML_UNAVAILABLE:
        out["power"] = round(val.value / 1000.0, 1)
    mem = types["mem"]()
    if call("nvmlDeviceGetMemoryInfo", handle, ctypes.byref(mem)) == 0 and mem.total:
        out["vram_total_mb"] = round(mem.total / 1048576.0)
        out["vram_used_mb"] = round(mem.used / 1048576.0)
    return out


def _nvidia_smi(slot):
    """nvidia-smi 兜底（NVML 用不了时）。要起子进程，结果缓存 5 秒，失败 30 秒内不再试。"""
    stats, fresh_until = _nvml["smi"]
    now = time.monotonic()
    if now < fresh_until:
        return stats
    stats = {}
    import shutil
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run(
                [exe, "--id=" + slot, "--query-gpu=" + ",".join(NVML_SMI_FIELDS.values()),
                 "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=2.0, check=True).stdout
        except (OSError, ValueError, subprocess.SubprocessError):
            out = ""
        rows = out.strip().splitlines()
        values = rows[0].split(",") if len(rows) == 1 else []
        if len(values) == len(NVML_SMI_FIELDS):
            for key, raw in zip(NVML_SMI_FIELDS, values):
                try:
                    v = float(raw)
                except ValueError:
                    continue
                if v == v and abs(v) != float("inf") and (key != "usage" or 0 <= v <= 100):
                    stats[key] = round(v, 1) if key == "power" else round(v)
    _nvml["smi"] = (stats, now + (5.0 if stats else 30.0))
    return stats


def nvidia_readings(dev):
    """NVIDIA 显卡的读数 {name, usage, temp, freq, power, vram_total_mb, vram_used_mb[, decode]}。
    显卡三件套（占用 / 温度频率功耗 / 显存）和型号共用这一份，0.5 秒缓存：
    采样线程每 tick 分三次来问，别每次都进 NVML。"""
    slot = pci_slot(dev)
    cached, cached_slot = _nvml["cache"]
    if slot and cached_slot == slot and cached.get("_ts") \
            and time.monotonic() - cached["_ts"] < 0.5:
        return cached
    val = _nvml_query(slot) if slot else None
    if val is None:
        val = dict(_nvidia_smi(slot)) if slot else {}
    if not val.get("name"):
        m = re.search(r"^Model:\s*(.+)$",
                      read_text(os.path.join(NVIDIA_INFO_ROOT, slot, "information"), ""), re.M)
        if m:
            val["name"] = m.group(1).strip()
    val["_ts"] = time.monotonic()
    _nvml["cache"] = (val, slot)
    return val


def pci_id(dev):
    if not dev:
        return ""
    for line in read_text(os.path.join(dev, "uevent"), "").splitlines():
        if line.startswith("PCI_ID="):
            parts = line.split("=", 1)[1].strip().split(":")
            if len(parts) == 2:
                return parts[1].lower()
    return ""


def gpu_model_name(dev, cpu_model, override=""):
    if IS_WIN:
        return (override or "").strip() or win_gpu()[0] or "GPU"
    if override:
        return override
    if not IS_WIN and dev and gpu_vendor(dev) == GPU_VENDOR_NVIDIA:
        # 4.5：NVIDIA 的型号问 NVML（"NVIDIA GeForce RTX 3060"），nouveau 下退
        # /proc/driver/nvidia。必须排在下面的 CPU 型号正则之前 —— AMD APU +
        # NVIDIA 独显的机器，CPU 型号里带着 "Radeon 780M"，照它取名会把独显叫成核显。
        return nvidia_readings(dev).get("name") or "NVIDIA GPU (10de:%s)" % (
            pci_id(dev).upper() or "?")
    vendor = gpu_vendor(dev)
    # APU 的型号常直接写在 CPU 型号里：AMD Ryzen 9 7940HS w/ Radeon 780M Graphics。
    # 4.6：只对核显这么取名 —— APU + AMD 独显的机器上，照 CPU 型号给独显取名会把它
    # 叫成核显（与上面 NVIDIA 那条同理）
    m = None if gpu_discrete(dev, vendor) else re.search(
        r"Radeon\s+(?:(\w+)\s+)?(\d{3}M)\b", cpu_model or "")
    if m:
        return "AMD Radeon %s" % m.group(2)
    pid = pci_id(dev)
    # 4.30：型号完全读系统，不再查任何硬编码表。
    # ① Kodi 日志 GL_RENDERER（Mesa 自报，Kodi「系统信息」页同款）—— 只在厂商
    #    对得上时采用，避免双显卡机器把主渲染卡的名字安到另一块卡上。
    gl = _gl_renderer_name()
    if gl and _gl_name_vendor_ok(gl, vendor):
        return gl
    # ② lspci -nn 按 PCI ID 精确匹配这块卡那一行，取系统 pci 库的商品名（系列级）。
    #    按 ID 匹配而非按序，双显卡不会张冠李戴。
    if pid:
        name = _lspci_model_name(vendor, pid)
        if name:
            return name
        # 系统两条路都读不到 → 厂商 + 核显/独显的大类，不冒充具体型号。
        if vendor == GPU_VENDOR_INTEL:
            return ("Intel 独显" if gpu_discrete(dev, vendor) else "Intel 核显")
        if vendor == "0x10de":
            return "NVIDIA 独显"
        return ("AMD 独显" if gpu_discrete(dev, vendor) else "AMD 核显")
    if vendor == GPU_VENDOR_INTEL:
        return "Intel 核显"
    # ARM 没有 PCI 厂商号：先问 Mali 驱动，再退回中性名字，
    # 绝不能落到 "AMD GPU"（ARM 盒子上会张冠李戴）
    mali = mali_gpu_name()
    if mali:
        return mali
    if IS_ARM:
        return "SoC 核显"
    return "GPU"


def gpu_busy_percent(dev):
    if IS_WIN:
        # PDH 的 \GPU Engine(*)：系统自带性能计数器，免提权、任何显卡都有。
        # 内部按「主显卡 + 按引擎求和 + 取最忙引擎」聚合，与任务管理器同口径。
        b = _sensor_bundle()
        v = (b.get("gpu") or {}).get("usage")
        if isinstance(v, (int, float)):
            return max(0.0, min(100.0, float(v)))
        return None
    if not dev:
        # ARM 盒子没有 DRM 节点：占用率走 Amlogic 的 /sys/class/mpgpu
        return mpgpu_util()
    if gpu_vendor(dev) == GPU_VENDOR_NVIDIA:
        v = nvidia_readings(dev).get("usage")
        return None if v is None else max(0, min(100, v))
    v = read_int(os.path.join(dev, "gpu_busy_percent"))
    if v is None and gpu_vendor(dev) in (GPU_VENDOR_AMD, GPU_VENDOR_INTEL):
        # 4.5：整卡占用率文件读不到（i915 一向没有，老内核的 amdgpu 也没有）——
        # 改用 Kodi 自己这个进程的 DRM 引擎计数（只算这一块卡的）
        v = drm_busy(dev)[0]
    return None if v is None else max(0, min(100, v))


# hwmon 里明显不是「GPU 核心 / 封装」的温度通道，挑 GPU 温度时跳过
_HWMON_TEMP_SKIP = ("vram", "mem", "mctrl", "pcie", "hotspot", "junction")


def _hwmon_gpu_temp(h):
    """hwmon 目录里的 GPU 温度（℃）；没有可信通道返回 None。

    4.27：以前只认 temp1_input。amdgpu、NVIDIA 和 i915 的 GPU 温度确实在 temp1，
    但 Xe 驱动的 Arc 独显不是——它的 temp1 只有标签，封装温度在 temp2_input
    （标签 pkg），后面依次是 vram / mctrl / pcie 和各显存通道。只读 temp1 会把
    Arc 的温度读成「---」。所以先读 temp1；没有再按标签挑：pkg 优先，其次任何
    不带 vram / mem 等字样的通道，按通道号从小到大；都不可信才认输。
    """
    def _num(p):
        m = re.fullmatch(r"temp(\d+)_input", os.path.basename(p))
        return int(m.group(1)) if m else -1

    t = read_int(os.path.join(h, "temp1_input"))
    if t is None:
        best = None                    # (优先级, 通道号, 原始值)
        for p in sorted(glob.glob(os.path.join(h, "temp[0-9]*_input")), key=_num):
            n = _num(p)
            if n <= 1:                 # temp1 已确认读不到，只看后面的通道
                continue
            v = read_int(p)
            if v is None:
                continue
            label = read_text(os.path.join(h, "temp%d_label" % n), "").lower()
            if any(k in label for k in _HWMON_TEMP_SKIP):
                continue
            rank = 2 if ("pkg" in label or "package" in label) else 1
            if best is None or rank > best[0]:
                best = (rank, n, v)
        if best is None:
            return None
        t = best[2]
    c = t / 1000.0
    if not (0.0 < c <= 150.0):         # 0 / 负数 / 明显异常（未标定、设备休眠）
        return None
    return round(c, 1)


def gpu_extra(dev):
    """返回 (温度, 当前核心频率 MHz, 封装功耗 W)。"""
    temp = freq = power = None
    # 4.26：来源标注必须跟本次读数走。旧版全局 GPU_TEMP_SRC 会残留上一次的
    # 「soc」，换到读不到温度的独显后快照仍带着「与 CPU 共用」的错误提示。
    globals()["GPU_TEMP_SRC"] = ""
    if IS_WIN:
        # 温度来自显卡驱动自带的用户态接口（NVIDIA NVML / AMD ADL），
        # 频率与功耗同理；AMD 在 RDNA3 之后拿不到功耗，如实给 None。
        b = _sensor_bundle()
        g = b.get("gpu") or {}
        t = g.get("temp_c")
        if isinstance(t, (int, float)) and 0 <= t <= 130:
            temp = round(float(t), 1)
        f = g.get("freq")
        if isinstance(f, int) and 0 < f <= 5000:
            freq = f
        p = g.get("power_w")
        if isinstance(p, (int, float)) and 0 <= p <= 1500:
            power = round(float(p), 1)
        return temp, freq, power
    if not dev:
        # ARM 盒子：mpgpu 频率 + 热区温度（GPU 热区没有就用 SoC 那颗）
        return gpu_extra_arm()

    if gpu_vendor(dev) == GPU_VENDOR_NVIDIA:
        # 4.5：NVIDIA 的读数先问 NVML（nvidia-smi 兜底）；缺的那几项再到下面试 hwmon
        nv = nvidia_readings(dev)
        temp, freq, power = nv.get("temp"), nv.get("freq"), nv.get("power")

    hwmons = sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*")))
    if hwmons:
        h = hwmons[0]
        # 4.27：按通道标签挑 GPU 温度（Xe 独显的封装温度在 temp2，不在 temp1）
        t = _hwmon_gpu_temp(h)
        if t is not None and temp is None:
            temp = t
            globals()["GPU_TEMP_SRC"] = "hwmon"
        p = read_int(os.path.join(h, "power1_average"))
        if p is None:
            p = read_int(os.path.join(h, "power1_input"))
        if p and power is None:
            power = round(p / 1e6, 1)
        # 4.5（移植 1.1.5）：较新的 amdgpu 在 hwmon 里给实时核心频率，比下面的
        # DPM 档位更即时；没有这个文件的机器照旧走 DPM 档位
        if freq is None:
            f = read_int(os.path.join(h, "freq1_input"))
            if f and f > 5000:                # 单位是 Hz
                f = round(f / 1e6)
            if f and 0 < f <= 5000:
                freq = f

    # 当前 DPM 档位：带 * 的那一行（amdgpu）
    if freq is None:
        for line in read_text(os.path.join(dev, "pp_dpm_sclk"), "").splitlines():
            if "*" in line:
                m = re.search(r"(\d+)\s*Mhz", line, re.I)
                if m:
                    freq = int(m.group(1))
                break
    if freq is None:
        # i915 没有 pp_dpm_sclk。4.5 起与 1.1.5 同序：先读实际频率 gt_act_freq_mhz，
        # 老内核没有它才读 gt_cur_freq_mhz（那是请求频率，空闲时也常报一个固定值）
        for fn in ("gt_act_freq_mhz", "gt_cur_freq_mhz"):
            v = read_int(os.path.join(dev, fn))
            if v:
                freq = v
                break
    # 4.26：修正 4.25 的一处过度概括——Intel 核显并非「全部只有一颗、与 CPU
    # 共用一颗」，来源必须如实分开标。
    # 4.27：按内核源码把 Linux 下 Intel 的口径说准（见 _hwmon_gpu_temp）：
    #   * i915 的 hwmon temp1_input 从 6.13 起才有，且只给 DG1 / DG2 独显
    #     （其它平台驱动里直接写 INVALID_MMIO_REG）；
    #   * Xe 驱动的 hwmon 只在独显上注册（xe_hwmon_register 开头就判 IS_DGFX），
    #     封装温度在 temp2_input（标签 pkg），没有 temp1_input。
    # 所以 Intel 核显（HD 620、Iris Xe、UHD、Core Ultra）在 Linux 下一律没有独立
    # GPU 温度可读，回退 CPU 封装温度并单独标成 cpu 是预期行为。封装温度是封装
    # 内全部传感器（含核显）的最高值，核显过热一定体现在这个数上，比显示「---」
    # 有用；但它是代理，不能说成核显自己的温度。ARM 那种全片共用一颗 SoC 传感器
    # 的场景仍由 gpu_temp_arm() 标 soc，两者口径分开。独显绝不做此回退——它有
    # 自己的温度，套 CPU 温度会张冠李戴。
    if temp is None and not gpu_discrete(dev):
        cpu_t = cpu_temp_c()
        if isinstance(cpu_t, (int, float)) and 0 <= cpu_t <= 150:
            temp = round(float(cpu_t), 1)
            globals()["GPU_TEMP_SRC"] = "cpu"
    return temp, freq, power


def all_discrete_gpu_power():
    """整机功耗合计用：机器上所有独显的封装功耗之和（W），与「显示哪块卡」无关。

    4.24 规则（用户确认）：显示哪块卡 = 接显示器的那块（find_gpu_device，不变）；
    GPU 栏功耗 = 当前显示卡的功耗（gpu_extra(self.gpu_dev)，不变）；而整机总功耗
    要把**每一块独显**的功耗都加进去——不管它接不接显示器。核显功耗已含在 CPU
    封装读数（RAPL package / AMD PPT）内，绝不在这里重复计。

    返回 None 表示没有任何独显功耗读数（纯核显 / ARM / 读不到）。

    平台差异：
      * Linux x86：枚举所有 DRM card，对每块独显各读一次 hwmon / NVML 功耗再求和；
      * Windows：无 sysfs 可枚举，侧车只报一块主显卡——沿用 4.23 口径，仅当它被
        认成独显时才计入，避免 APU 核显与 CPU Package 重复；
      * ARM：无独显概念，返回 None。
    """
    if IS_WIN:
        return gpu_extra(None)[2] if _win_display_is_discrete() else None
    if IS_ARM:
        return None
    total = None
    for dev, vendor in drm_cards():
        if not gpu_discrete(dev, vendor):
            continue
        try:
            p = gpu_extra(dev)[2]
        except Exception:                          # noqa: BLE001
            p = None
        if isinstance(p, (int, float)) and p > 0:
            total = p if total is None else round(total + p, 1)
    return total


def gpu_fan_rpm(dev):
    """显卡风扇转速（RPM）；读不到返回 None。

    Linux：显卡自己 hwmon 下的 fan1_input（amdgpu / radeon 都有，测试盒实测 1100~1200）。
    NVML / nvidia-smi 只给百分比、nouveau 多数卡不报转速，所以 NVIDIA 留空；ARM 的
    mpgpu 没有风扇节点；Windows 的厂商接口同样只有百分比（fan_pct）。
    与温度 / 频率 / 功耗一样由采样线程每秒读一次（Sampler.gpu_fan），不在请求里读。
    """
    if IS_WIN or not dev or IS_ARM:
        return None
    return _gpu_fan_rpm(dev) or None


def gpu_vram(dev):
    """APU 上 VRAM 是 BIOS 里预留的 UMA 帧缓冲，不是内存条容量。"""
    if IS_WIN:
        # 总量取注册表 HardwareInformation.qwMemorySize（驱动上报的专用显存），
        # 已用量取 PDH \GPU Adapter Memory(*)\Dedicated Usage，两者口径一致
        total = win_gpu()[1]
        b = _sensor_bundle()
        used = (b.get("gpu") or {}).get("vram_used_mb")
        if not isinstance(used, int):
            used = None
        return total, used
    if not dev:
        return None, None
    if gpu_vendor(dev) == GPU_VENDOR_NVIDIA:
        # 4.5：NVIDIA 的显存在 NVML 里（独显的真实显存；驱动不暴露 mem_info_vram_*）
        nv = nvidia_readings(dev)
        if nv.get("vram_total_mb"):
            return nv["vram_total_mb"], nv.get("vram_used_mb")
    total = read_int(os.path.join(dev, "mem_info_vram_total"))
    used = read_int(os.path.join(dev, "mem_info_vram_used"))
    if not total:
        return None, None
    return (round(total / 1048576.0), round((used or 0) / 1048576.0))


# --------------------------------------------------------------------------
# CPU 功耗
#
# 取值顺序（能拿到真实值就绝不估算）：
#   1. RAPL —— 内核 RAPL 子系统暴露的封装（package）域能量计数器，单位微焦。
#      Intel 由 intel_rapl_msr 提供；AMD Zen 同样支持（同一驱动，读 MSR 0xC001029B）。
#      两次采样求差 ÷ 时间 = 封装功耗。这是内核里的真实硬件计数，不是估算。
#   2. APU 封装传感器 —— 核显 amdgpu 的 power1_*（label=PPT）在 APU 上与
#      CPU 共享同一封装功耗，可作真实但略滞后的替代来源（仅在 APU 上成立）。
#   3. 使用率模型 —— 前两者都不可用时的估算，误差大，界面上会带 ≈ 前缀。
#
# 任何一档读不到都只降级、不抛异常，绝不影响采样线程与 HTTP 响应。
# --------------------------------------------------------------------------
RAPL_GLOB = "/sys/class/powercap/intel-rapl*"
POWER_W_MIN, POWER_W_MAX = 0.0, 2000.0      # 合理性区间，超出视为读数异常

# 估算模式（第 3 档）的默认参数：(空闲 W, 满载 W)，按厂商给保守值
# arm：电视盒子 SoC 整包（4×A73 + 2×A53 + Mali，如 S922X）典型区间，
#      仅用于「没有任何真实功耗传感器」时的量级参考，界面始终带 ≈ 前缀。
CPU_POWER_PRESET = {
    "amd": (8.0, 65.0),
    "intel": (6.0, 65.0),
    "arm": (2.5, 12.0),
    "other": (5.0, 45.0),
}

POWER_SRC_LABEL = {
    "rapl": "RAPL 封装功耗（实测）",
    "amd_energy": "AMD amd_energy 套接字能耗（实测）",
    "ppt": "APU 封装传感器 PPT（实测，略有滞后）",
    "rapl_dram": "RAPL DRAM 域（实测）",
    "win_sensor": "系统传感器封装功耗（实测）",
    "model": "使用率功率估算（非实测）",
    "none": "无可用功耗数据源",
}

# 哪些来源属于"真实传感器读数"（非功率估算）
POWER_REAL_SOURCES = {"rapl", "amd_energy", "ppt", "rapl_dram", "win_sensor"}


# --------------------------------------------------------------------------
# 通用功耗采集工具：能量差分、hwmon 枚举、传感器探测
# --------------------------------------------------------------------------
def energy_watts_delta(path, rng, last):
    """通用能量差分：读 energy(µJ) 路径，与上次采样求差 ÷ 时间 = 功率(W)。

    last: 调用方持有的 dict，{path: (uj, monotonic)}，本函数就地更新。
    rng:  计数器满量程 max_energy_range_uj，用于回绕修正；0/None 表示未知量程。
    首次调用只建基线返回 None；区间过短 / 异常跳变 / 超量程返回 None，不抛异常。
    供 RAPL package/dram/psys、amd_energy 等所有 µJ 能量计数器复用。
    """
    uj = read_int(path)
    if uj is None:
        return None
    now = time.monotonic()
    prev = last.get(path)
    last[path] = (uj, now)
    if prev is None:
        return None
    d = uj - prev[0]
    if rng:
        if d < 0:
            d += rng
        if d < 0 or d > rng * 0.5:          # 归零或异常跳变，丢弃本轮
            return None
    elif d < 0:
        return None
    dt = now - prev[1]
    if dt <= 0.05:
        return None
    w = d / dt / 1e6
    if not (POWER_W_MIN <= w <= POWER_W_MAX):
        return None
    return round(w, 1)


def rapl_domain_path(name):
    """在 /sys/class/powercap 下按精确 name 找一个 RAPL 域，返回 (energy_path, range)。

    用于 psys / dram 等非 package 域；多封装 package 域仍由 rapl_packages() 求和。
    """
    target = (name or "").strip().lower()
    for d in sorted(glob.glob(RAPL_GLOB)):
        if read_text(os.path.join(d, "name"), "").strip().lower() != target:
            continue
        energy = os.path.join(d, "energy_uj")
        rng = read_int(os.path.join(d, "max_energy_range_uj"), 0) or 0
        if os.path.exists(energy):
            return energy, rng
    return None, 0


def hwmon_power_sensors(d):
    """该 hwmon 目录下所有即时功率通道 power*_(input|average)：[{idx,label,path}]。"""
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in sorted(names):
        m = re.match(r"power(\d+)_(?:input|average)$", fn)
        if not m:
            continue
        idx = int(m.group(1))
        label = read_text(os.path.join(d, "power%d_label" % idx), "").strip()
        out.append({"idx": idx, "label": label, "path": os.path.join(d, fn)})
    return out


def hwmon_energy_sensors(d):
    """该 hwmon 目录下所有能量通道 energy*_input：[{idx,label,path}]（amd_energy 用）。"""
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for fn in sorted(names):
        m = re.match(r"energy(\d+)_input$", fn)
        if not m:
            continue
        idx = int(m.group(1))
        label = read_text(os.path.join(d, "energy%d_label" % idx), "").strip()
        out.append({"idx": idx, "label": label, "path": os.path.join(d, fn)})
    return out


def _card_hwmon_is_vddnb(dev):
    """这块 AMD 卡的 hwmon 是否有 in1_label=vddnb（APU 集成显卡的电压域）。

    与 LE.Monitor 1.1.11 同口径：vddnb 是 AMD APU 上「CPU 侧封装/核显」的
    电压域标签，独显（Navi）没有这个标签。用来区分 APU 核显和 AMD 独显。
    """
    if not dev:
        return False
    try:
        for h in glob.glob(os.path.join(dev, "hwmon", "hwmon*")):
            for fn in ("in1_label", "in0_label"):
                if read_text(os.path.join(h, fn), "").strip().lower() == "vddnb":
                    return True
    except Exception:                                  # noqa: BLE001
        pass
    return False


def _win_display_is_discrete():
    """Windows：当前显示卡是不是独立显卡（用于功耗叠加判断）。

    Windows 没有 DRM sysfs，gpu_dev 恒为 None；这里改从「正在显示的那块卡」的
    型号名判断——与 find_gpu_device 的「接显示设备优先」同口径。win_gpu() 取的是
    专用显存最大的适配器（核显共享内存极小），独显型号带 RX/RTX/GTX/Arc/Pro 等
    特征；核显多是 Radeon 780M/Graphics、UHD/Iris 这类。认不出一律返回 False
    （保守当核显，沿用旧行为），绝不把独显功耗误丢。
    """
    if not IS_WIN:
        return False
    name = (win_gpu()[0] or "").lower()
    if not name:
        return False
    if re.search(r"\b(rx|rtx|gtx)\s?\d{3,4}\b|geforce|quadro|\barc\b|"
                 r"radeon\s+(pro|firepro)|firepro|tesla", name):
        return True
    return False


def is_apu(gpu_dev=None):
    """功耗叠加用：当前显示的 GPU 是否与 CPU 同封装（APU 核显 → 功耗不叠加）。

    4.22 修正一个真 bug：旧实现只看 CPU 型号带不带 Radeon，于是「AMD APU +
    独立显卡」（如 8700G 插 RX 7600、7840HS 挂 Arc）会被误判为 APU，让独显
    功耗被 `if not is_apu_flag` 直接丢弃 —— 正是「独显功率读不到」的主因。

    4.23 补齐 Windows：Windows 没有 sysfs（gpu_dev 恒 None），4.22 的修复没覆盖。
    现在 Windows 走 _win_display_is_discrete() 看当前显示卡型号：独显 → 叠加，
    只有 CPU 是 AMD APU 且显示卡认不出是独显时才视为 APU。

    新规则（有 gpu_dev 时，Linux/ARM）：判断的是**这块卡**，不是 CPU：
      1. 非 AMD 卡（NVIDIA / Intel / 无卡）→ 不是同封装核显，功耗照常叠加；
      2. AMD 卡的 PCI 设备号落在独显段（gpu_discrete=True，如 RX 67xx/76xx、
         79xx）→ 独显，照常叠加；
      3. AMD 卡 hwmon 有 vddnb，或设备号在核显段（Phoenix 15bf 等）→ 核显，
         功耗已含在 CPU 封装内，不叠加。
    gpu_dev=None 且非 Windows 时退回旧的「CPU 型号」判断，保持老调用兼容。
    """
    if gpu_dev is None:
        if IS_WIN:
            # 4.23：Windows 上 AMD APU 型号 + 已识别独显 ≠ APU，功耗要叠加
            if cpu_vendor_class() == "amd" and "radeon" in (cpu_model_name() or "").lower():
                return not _win_display_is_discrete()
            return False
        return cpu_vendor_class() == "amd" and "radeon" in (cpu_model_name() or "").lower()
    vendor = gpu_vendor(gpu_dev)
    if vendor != GPU_VENDOR_AMD:
        return False
    # vddnb 是 APU 核显最可靠的硬件信号，先于号段判断：号段认不出的 AMD 卡
    # 只要有 vddnb 就判为核显（LE.Monitor 同口径），避免误当独显叠加功耗。
    if _card_hwmon_is_vddnb(gpu_dev):
        return True
    if pci_device_id(gpu_dev) == "15bf":
        return True
    if gpu_discrete(gpu_dev, vendor):
        return False
    # 其余 AMD 卡（号段认不出的核显）退回 CPU 型号判断，宁可维持旧行为
    return "radeon" in (cpu_model_name() or "").lower()


# ---- 功率插座实测校准：PCHIP 保形平滑插值 ----
# 锚点 (传感器汇总 raw W, 目标插座显示值 W)：
#   ≤25W 不补偿；40→44、60→70、75→91 为早期对标；
#   54.615→65 为"显示 63W 偏低 2W"补测点反解的 raw，消除该段系统偏差。
# 用 PCHIP（Fritsch-Carlson 保形单调三次插值）替代分段直线：
#   · 精确过锚点（残差 0）            → 对标点无系统偏差
#   · 单调递增 + 无过冲               → 避免凸曲线段直线插值导致的中间低估
#   · 一阶导数连续                   → 消除节点处斜率跳变，显示无突变
#   · 无状态纯函数                   → 不引入滞后，保持实时响应
# 超过末点按端点导数外推；≤首点返回原值（不补偿）。
POWER_CAL_ANCHORS = (
    (25.0, 25.0),
    (40.0, 44.0),
    (54.615, 65.0),
    (60.0, 70.0),
    (75.0, 91.0),
)


def _pchip_slopes(x, y):
    """Fritsch-Carlson 保形单调插值的节点导数。"""
    n = len(x)
    if n < 2:
        return [0.0] * n
    h = [x[i + 1] - x[i] for i in range(n - 1)]
    d = [(y[i + 1] - y[i]) / h[i] for i in range(n - 1)]
    m = [0.0] * n
    if n == 2:
        m[0] = m[1] = d[0]
        return m
    m[0] = ((2 * h[0] + h[1]) * d[0] - h[0] * d[1]) / (h[0] + h[1])
    if m[0] * d[0] <= 0:
        m[0] = 0.0
    elif d[0] * d[1] <= 0 and abs(m[0]) > abs(3 * d[0]):
        m[0] = 3 * d[0]
    m[-1] = ((2 * h[-1] + h[-2]) * d[-1] - h[-1] * d[-2]) / (h[-1] + h[-2])
    if m[-1] * d[-1] <= 0:
        m[-1] = 0.0
    elif d[-1] * d[-2] <= 0 and abs(m[-1]) > abs(3 * d[-1]):
        m[-1] = 3 * d[-1]
    for k in range(1, n - 1):
        if d[k - 1] * d[k] <= 0:
            m[k] = 0.0
        else:
            w1 = 2 * h[k] + h[k - 1]
            w2 = h[k] + 2 * h[k - 1]
            m[k] = (w1 + w2) / (w1 / d[k - 1] + w2 / d[k])
    return m


def _pchip_eval(x, y, m, xi):
    """PCHIP 插值求值：≤首点返回 xi（不补偿），≥末点按端点导数外推。"""
    n = len(x)
    if xi <= x[0]:
        return xi
    if xi >= x[-1]:
        return y[-1] + m[-1] * (xi - x[-1])
    lo, hi = 0, n - 1
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if x[mid] <= xi:
            lo = mid
        else:
            hi = mid
    k = lo
    h = x[k + 1] - x[k]
    t = (xi - x[k]) / h
    h00 = 2 * t ** 3 - 3 * t ** 2 + 1
    h10 = t ** 3 - 2 * t ** 2 + t
    h01 = -2 * t ** 3 + 3 * t ** 2
    h11 = t ** 3 - t ** 2
    return h00 * y[k] + h10 * h * m[k] + h01 * y[k + 1] + h11 * h * m[k + 1]


_PCHIP_X = [a[0] for a in POWER_CAL_ANCHORS]
_PCHIP_Y = [a[1] for a in POWER_CAL_ANCHORS]
_PCHIP_M = _pchip_slopes(_PCHIP_X, _PCHIP_Y)


def calibrate_display_power(w):
    """把分项汇总/估算显示功率 w（W）修正为贴近功率插座实测的显示值。
    PCHIP 保形平滑插值，精确过锚点、单调、一阶导数连续、无过冲。
    返回修正后功率（W，1 位小数）；w 为 None 时返回 None。"""
    if w is None:
        return None
    return round(_pchip_eval(_PCHIP_X, _PCHIP_Y, _PCHIP_M, w), 1)


class SystemPower(object):
    """整机功耗聚合器：实测优先、分级降级，负责去重与可信度标注。

    整机合计 total 的取值优先级（高 → 低）：
      acpi      ACPI 4.0 Power Meter 直读（固件声明的整机/平台功耗）
      psys      Intel RAPL psys 域（整个 SoC：CPU + 核显 + 内存控制器）
      pkg_dram  RAPL package + DRAM 实测（SoC + 内存颗粒，Intel 常见）
      sum       分项汇总：CPU 封装 + 独显 GPU + 硬盘 + 内存（实测/估算混合）
      est       全无实测，纯功率估算（使用率模型）

    去重铁律：
      * acpi / psys 覆盖范围内的子项绝不叠加进 total（仅在诊断里展示，防重复计数）
      * APU 的核显功耗已含在 CPU 封装内，绝不叠加 GPU 项
    """

    MODE_LABEL = {
        "acpi": "整机实测",
        "psys": "平台实测",
        "pkg_dram": "SoC+内存实测",
        "sum": "功率估算:",
        "est": "功率估算:",
    }
    MODE_NOTE = {
        "acpi": "范围以固件声明为准（ACPI Power Meter）",
        "psys": "SoC 整域（CPU+核显+内存控制器），不含硬盘/风扇/外设",
        "pkg_dram": "CPU 封装 + DRAM 实测，不含独显/硬盘/风扇",
        "sum": "实测与估算混合，仅供参考",
        "est": "无任何真实功耗传感器，按功率估算，仅供参考",
    }

    def __init__(self, gpu_dev=None):
        self.gpu_dev = gpu_dev
        self.acpi = []            # [{path,label,model,oem}]
        self.board = []           # [{chip,label,path}]  仅诊断展示，不计入 total
        self.psys = None          # (energy_path, rng) 或 None
        self._psys_last = {}
        self.mode = "est"
        self.total = None
        self.measured = False
        self.confidence = "low"
        self._result = {
            "total": None, "raw_total": None, "calibrated": False, "src": "est",
            "src_label": self.MODE_LABEL["est"], "note": self.MODE_NOTE["est"],
            "measured": False, "confidence": "low", "gpu_w": None, "sensors": [],
        }
        self._scan()

    # ---- 启动时一次性探测 ----
    def _scan(self):
        # 1) ACPI 4.0 Power Meter（整机直读的首选）
        for d in list_hwmon_dirs():
            if read_text(os.path.join(d, "name"), "").strip().lower() != "power_meter":
                continue
            for ch in hwmon_power_sensors(d):
                idx = ch["idx"]
                self.acpi.append({
                    "path": ch["path"], "label": ch["label"],
                    "model": read_text(os.path.join(d, "power%d_model_number" % idx), ""),
                    "oem": read_text(os.path.join(d, "power%d_oem_info" % idx), ""),
                })
        # 2) RAPL psys 域（Intel 平台整 SoC）
        energy, rng = rapl_domain_path("psys")
        self.psys = (energy, rng) if energy else None
        # 3) 板载其它功率传感器（nct6775/it87 等）——排除 GPU 设备 hwmon 与已覆盖的
        gpu_hwmons = set()
        if self.gpu_dev:
            for h in glob.glob(os.path.join(self.gpu_dev, "hwmon", "hwmon*")):
                gpu_hwmons.add(os.path.realpath(h))
        for d in list_hwmon_dirs():
            name = read_text(os.path.join(d, "name"), "").strip().lower()
            if name in ("power_meter", "amd_energy"):
                continue
            if os.path.realpath(d) in gpu_hwmons:
                continue
            for ch in hwmon_power_sensors(d):
                self.board.append({"chip": name, "label": ch["label"], "path": ch["path"]})

    def _read_uw(self, path):
        """即时功率传感器（µW）→ W，异常返回 None。"""
        v = read_int(path)
        if not v:
            return None
        w = v / 1e6
        return w if (POWER_W_MIN <= w <= POWER_W_MAX) else None

    # ---- 每 tick 计算 ----
    def sample(self, cpu_info, disk_info, mem_info, gpu_power, is_apu_flag):
        try:
            self._result = self._compute(cpu_info, disk_info, mem_info,
                                         gpu_power, is_apu_flag)
            self.mode = self._result["src"]
            self.total = self._result["total"]
            self.measured = self._result["measured"]
            self.confidence = self._result["confidence"]
        except Exception as exc:
            print("[warn] system power error: %r" % (exc,), file=sys.stderr)
            self._result = dict(self._result, total=None, raw_total=None,
                                calibrated=False, src="est",
                                src_label=self.MODE_LABEL["est"], measured=False)
        return self._result

    def info(self):
        return self._result

    def _compute(self, cpu, disk, mem, gpu_power, is_apu_flag):
        sensors = []

        # ---- 整机直读：ACPI Power Meter ----
        acpi_w = None
        for a in self.acpi:
            w = self._read_uw(a["path"])
            detail = " ".join(x for x in (a["model"], a["oem"]) if x).strip()
            sensors.append({
                "name": "acpi_power_meter",
                "label": a["label"] or detail or "Power",
                "scope": "system", "w": w, "real": True,
            })
            if acpi_w is None and w is not None:
                acpi_w = w

        # ---- 平台直读：RAPL psys ----
        psys_w = None
        if self.psys:
            psys_w = energy_watts_delta(self.psys[0], self.psys[1], self._psys_last)
            sensors.append({"name": "rapl_psys", "label": "psys",
                            "scope": "soc", "w": psys_w, "real": True})

        # ---- 分项：汇总各组件上报的原始传感器（诊断用）与瓦数/实测性 ----
        cpu_w = (cpu or {}).get("w")
        cpu_real = bool((cpu or {}).get("real"))
        for s in (cpu or {}).get("sensors", []) or []:
            sensors.append(s)

        disk_w = (disk or {}).get("power")
        disk_items = (disk or {}).get("items", []) or []
        disk_real = bool(disk_items) and all(it.get("real") for it in disk_items)
        for it in disk_items:
            sensors.append({
                "name": "disk_" + (it.get("name") or ""),
                "label": it.get("type_label") or "",
                "scope": "disk", "w": it.get("power"),
                "real": bool(it.get("real")),
            })

        mem_w = (mem or {}).get("power")
        mem_real = (mem or {}).get("src") == "rapl_dram"
        for s in (mem or {}).get("sensors", []) or []:
            sensors.append(s)

        gpu_real = gpu_power is not None
        sensors.append({"name": "gpu", "label": "GPU", "scope": "gpu",
                        "w": gpu_power, "real": gpu_real})

        # 板载其它功率传感器（仅诊断，不计入 total，避免与封装重复计数）
        for b in self.board:
            w = self._read_uw(b["path"])
            sensors.append({
                "name": "board_" + (b["chip"] or "unknown"),
                "label": b["label"] or b["chip"] or "board",
                "scope": "board", "w": w, "real": w is not None,
            })

        # ---- 决定 total / 模式 / 可信度 ----
        # 4.24：gpu_power 现在专指「所有独显功耗之和」，核显功耗已含在 CPU 封装内，
        # 所以凡是分项相加的模式都要把它计入；只有 acpi 整机表实测涵盖一切，才不叠加。
        if acpi_w is not None:
            # ACPI Power Meter 是整机电表，已含独显，再叠加会重复计数
            total, mode, measured, conf = acpi_w, "acpi", True, "high"
        elif psys_w is not None:
            # psys = SoC 整域（CPU + 核显 + 内存控制器），不含独显这块 PCI 设备
            total, mode, measured, conf = round(psys_w + (gpu_power or 0), 1), "psys", True, "high"
        else:
            if cpu_real and mem_real:
                # SoC（CPU 封装，含核显）+ 内存颗粒 实测；独显另算
                total = round((cpu_w or 0) + (mem_w or 0) + (gpu_power or 0), 1)
                mode, measured, conf = "pkg_dram", True, "medium"
            else:
                parts = []
                if cpu_w is not None:
                    parts.append(cpu_w)
                if gpu_power is not None:          # 独显功耗（已排除核显），无条件计入
                    parts.append(gpu_power)
                if disk_w is not None:
                    parts.append(disk_w)
                if mem_w is not None:
                    parts.append(mem_w)
                total = round(sum(parts), 1) if parts else None
                any_real = cpu_real or disk_real or mem_real or gpu_real
                measured = bool(parts) and cpu_real and disk_real and mem_real \
                    and (is_apu_flag or gpu_real)
                mode = "sum" if any_real else "est"
                conf = "medium" if any_real else "low"

        # 插座实测校准：对分项汇总/估算/pkg_dram 模式补偿
        # （acpi/psys 已是整机直读，不二次修正，避免双重校准）
        raw_total = total
        calibrated = False
        if mode in ("sum", "est", "pkg_dram") and total is not None:
            total = calibrate_display_power(total)
            calibrated = total != raw_total
        note = self.MODE_NOTE.get(mode, "")
        if calibrated:
            note = note + "（已按插座实测校准）"
        return {
            "total": total,
            "raw_total": raw_total,
            "calibrated": calibrated,
            "src": mode,
            "src_label": self.MODE_LABEL.get(mode, mode),
            "note": note,
            "measured": measured,
            "confidence": conf,
            # 4.24：Total 里计入的独显功耗之和（核显已含在 CPU 封装，不在其中）。
            # 前端功率胶囊明细用它，而不是 GPU 栏那块「当前显示卡」的功耗。
            "gpu_w": gpu_power,
            "sensors": sensors,
        }

    # ---- 启动日志用：探测表 ----
    def scan_summary(self):
        lines = []
        if self.acpi:
            for a in self.acpi:
                lbl = a["label"] or a["oem"] or "Power"
                lines.append("  ACPI Power Meter: %s  (%s)" % (lbl, a["path"]))
        else:
            lines.append("  ACPI Power Meter: 未探测到（多数消费级主板无此接口）")
        if self.psys:
            lines.append("  RAPL psys 域: %s" % self.psys[0])
        else:
            # 提示语按实际平台给，别在 Intel + Windows 上说「AMD 平台无此域」
            if IS_WIN:
                hint = "Windows 无 powercap 接口"
            elif "AuthenticAMD" in cpu_vendor():
                hint = "AMD 平台无此域"
            else:
                hint = "当前内核未暴露该域"
            lines.append("  RAPL psys 域: 未探测到（%s）" % hint)
        if self.board:
            for b in self.board:
                lines.append("  板载功率传感器: %s  label=%s  (%s)"
                             % (b["chip"], b["label"] or "-", b["path"]))
        else:
            lines.append("  板载功率传感器: 未探测到（EC/SuperIO 模块未加载或无该传感器）")
        return lines


def cpu_vendor():
    """厂商 ID：GenuineIntel / AuthenticAMD / 空。

    Linux 读 /proc/cpuinfo 的 vendor_id；Windows 读注册表 VendorIdentifier
    （同一套字符串，所以 cpu_vendor_class() 不用改）。
    """
    if IS_WIN:
        return win_cpu_vendor()
    m = re.search(r"^vendor_id\s*:\s*(\S+)", read_text("/proc/cpuinfo", ""), re.M)
    return m.group(1) if m else ""


def cpu_vendor_class():
    v = cpu_vendor().lower()
    if "intel" in v:
        return "intel"
    if "amd" in v:
        return "amd"
    if IS_ARM:
        return "arm"          # ARM 无 vendor_id，靠架构判定
    return "other"


def rapl_packages():
    """枚举 RAPL 封装域，返回 [(energy_uj 路径, max_energy_range_uj)]。

    只认 name 以 package 开头的域：core / uncore / dram 等子域会重复计数。
    energy_uj 在部分发行版是 root-only(0400)，非 root 运行时读失败即自动降级。
    """
    out = []
    for d in sorted(glob.glob(RAPL_GLOB)):
        name = read_text(os.path.join(d, "name"), "").strip().lower()
        if not name.startswith("package"):
            continue
        energy = os.path.join(d, "energy_uj")
        rng = read_int(os.path.join(d, "max_energy_range_uj"), 0)
        if rng and os.path.exists(energy):
            out.append((energy, rng))
    return out


def amd_energy_socket_paths():
    """AMD amd_energy 驱动暴露的套接字能量计数器：返回 [(energy 路径, 量程 0)]。

    amd_energy 走 hwmon（非 powercap），energy[N]_input 标签为 EsocketX / EcoreX，
    单位 µJ。只取 Esocket（整个套接字≈封装），不取 Ecore（单核心会重复计数）。
    量程未知（驱动不提供 max_range），差分用 rng=0，仅丢弃负跳变。
    """
    out = []
    for d in list_hwmon_dirs():
        if read_text(os.path.join(d, "name"), "").strip().lower() != "amd_energy":
            continue
        for ch in hwmon_energy_sensors(d):
            if (ch["label"] or "").lower().startswith("esocket"):
                out.append((ch["path"], 0))
    return out


def apu_package_power_path(gpu_dev=None):
    """APU 上 amdgpu 的 PPT 传感器等于整个封装功耗，可作真实来源。

    三个条件同时成立才认，避免把台式机独显的 GPU 功耗当成 CPU 功耗：
      * 厂商是 AMD
      * CPU 型号名里带 Radeon（APU 的自述特征）
      * amdgpu 上报的 power1_label 恰好是 PPT
    """
    if cpu_vendor_class() != "amd":
        return None
    if "radeon" not in (cpu_model_name() or "").lower():
        return None
    dev = gpu_dev or find_gpu_device()
    if not dev:
        return None
    hwmons = sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*")))
    if not hwmons:
        return None
    h = hwmons[0]
    if read_text(os.path.join(h, "power1_label"), "").strip().upper() != "PPT":
        return None
    for fn in ("power1_average", "power1_input"):
        p = os.path.join(h, fn)
        if os.path.exists(p):
            return p
    return None


class CpuPower(object):
    """CPU 功耗计量器：RAPL → APU PPT → 使用率模型，逐级降级。"""

    def __init__(self, conf=None, gpu_dev=None, interval=1.0):
        conf = conf or {}
        self.interval = float(interval)
        self.vendor = cpu_vendor_class()
        self.packages = []
        self.amd_sockets = []    # [(energy 路径, 量程)]  amd_energy 的 Esocket 域
        self._amd_last = {}      # amd_energy 差分基线
        self.ppt_path = None
        self.mode = "none"
        self.watt = None
        self._last = {}          # energy 路径 -> (uj, monotonic)
        self._ema = None
        self._fail = 0

        p_idle, p_peak = CPU_POWER_PRESET.get(self.vendor, CPU_POWER_PRESET["other"])
        idle = conf.get("cpu_power_idle_w")
        peak = conf.get("cpu_power_peak_w")
        self.idle_w = float(idle) if isinstance(idle, (int, float)) else p_idle
        self.peak_w = float(peak) if isinstance(peak, (int, float)) else p_peak
        if self.peak_w <= self.idle_w:
            self.idle_w, self.peak_w = p_idle, p_peak

        # Windows：没有 RAPL，也没有 powercap，封装功耗只有一条来源——
        # 机器上已运行的硬件监控程序（LibreHardwareMonitor / AIDA64）报的
        # CPU Package 功耗。有就用实测，没有就退回使用率估算，与既有行为一致。
        if IS_WIN:
            self.win_watt = self._read_win()
            self.mode = "win_sensor" if self.win_watt is not None else (
                "model" if self.vendor != "other" else "none")
            self.watt = self.win_watt
            return

        # 真实源优先级：RAPL package → AMD amd_energy socket → APU PPT → 模型
        try:
            self.packages = rapl_packages()
        except Exception:
            self.packages = []
        if self.packages:
            self.mode = "rapl"
            self._prime()          # 先记基线，首个采样点就有值，不必等两拍
        else:
            try:
                self.amd_sockets = amd_energy_socket_paths()
            except Exception:
                self.amd_sockets = []
            if self.amd_sockets:
                self.mode = "amd_energy"
                self._prime_amd()
            else:
                self._try_ppt(gpu_dev)

    def _prime(self):
        now = time.monotonic()
        for path, _rng in self.packages:
            uj = read_int(path)
            if uj is not None:
                self._last[path] = (uj, now)

    def _read_win(self):
        """Windows：取硬件监控程序报的 CPU 封装功耗（W）；没有返回 None。"""
        b = _sensor_bundle()
        w = (b.get("cpu") or {}).get("power_w")
        if isinstance(w, (int, float)) and POWER_W_MIN <= w <= POWER_W_MAX:
            return round(float(w), 1)
        return None

    def _prime_amd(self):
        now = time.monotonic()
        for path, _rng in self.amd_sockets:
            self._amd_last[path] = (read_int(path) or 0, now)

    # ---- 降级 ----
    def _try_amd_then_ppt(self):
        """RAPL 失效后逐级尝试：amd_energy → PPT → 模型。"""
        try:
            self.amd_sockets = amd_energy_socket_paths()
        except Exception:
            self.amd_sockets = []
        if self.amd_sockets:
            self.mode = "amd_energy"
            self._prime_amd()
        else:
            self._try_ppt()

    def _try_ppt(self, gpu_dev=None):
        try:
            self.ppt_path = apu_package_power_path(gpu_dev)
        except Exception:
            self.ppt_path = None
        if self.ppt_path:
            self.mode = "ppt"
        else:
            self.mode = "model" if self.vendor != "other" else "none"

    # ---- 对外 ----
    def sample(self, usage=None):
        """每次采样线程 tick 调一次；失败只降级，不抛异常。"""
        try:
            # Windows 上传感器程序可能在插件启动之后才开（或先开后被关），
            # 所以两个方向都要能切：估算 ↔ 实测。这里负责「升级」这一侧。
            if IS_WIN and self.mode in ("model", "none"):
                w = self._read_win()
                if w is not None:
                    self.mode, self.watt, self._fail = "win_sensor", w, 0
                    return
            if self.mode == "win_sensor":
                w = self._read_win()
                if w is not None:
                    self.watt, self._fail = w, 0
                    return
                self._fail += 1
                if self._fail < 5:          # 硬件监控程序偶发卡顿，先等几拍
                    return
                # 连续读不到 → 程序被关掉了，退回估算，且不再反复试探
                self.mode = "model" if self.vendor != "other" else "none"
            if self.mode == "rapl":
                w = self._read_rapl()
                if w is not None:
                    self.watt, self._fail = w, 0
                    return
                self._fail += 1
                if self._fail < 3:          # 偶发一次读空不算失效
                    return
                self.packages = []
                self._try_amd_then_ppt()
            if self.mode == "amd_energy":
                w = self._read_amd_energy()
                if w is not None:
                    self.watt, self._fail = w, 0
                    return
                self._fail += 1
                if self._fail < 3:
                    return
                self.amd_sockets = []
                self._try_ppt()
            if self.mode == "ppt":
                w = self._read_ppt()
                if w is not None:
                    self.watt, self._fail = w, 0
                    return
                self._fail += 1
                if self._fail < 3:
                    return
                self.ppt_path = None
                self.mode = "model" if self.vendor != "other" else "none"
            if self.mode == "model":
                self.watt = self._model(usage)
            else:
                self.watt = None
        except Exception as exc:
            print("[warn] cpu power error: %r" % (exc,), file=sys.stderr)
            self.watt = None

    def info(self):
        return {"w": self.watt, "src": self.mode,
                "real": self.mode in POWER_REAL_SOURCES,
                "sensors": self.raw_sensors()}

    def raw_sensors(self):
        """供 SystemPower 诊断面板展示的底层传感器条目。"""
        if self.mode == "win_sensor":
            return [{"name": "win_cpu_package", "label": "CPU 封装（系统传感器）",
                     "scope": "cpu", "w": self.watt, "real": True}]
        if self.mode == "rapl":
            return [{"name": "rapl_package", "label": "CPU 封装", "scope": "cpu",
                     "w": self.watt, "real": True}]
        if self.mode == "amd_energy":
            return [{"name": "amd_energy_socket", "label": "CPU 套接字", "scope": "cpu",
                     "w": self.watt, "real": True}]
        if self.mode == "ppt":
            return [{"name": "amdgpu_ppt", "label": "APU PPT", "scope": "cpu",
                     "w": self.watt, "real": True}]
        return []

    def src_label(self):
        return POWER_SRC_LABEL.get(self.mode, POWER_SRC_LABEL["none"])

    # ---- 三档实现 ----
    def _read_rapl(self):
        """多个封装域的微焦增量求和 ÷ 最小采样间隔 = 总封装功耗。"""
        total_uj = 0.0
        dt_min = None
        baseline = False
        for path, rng in self.packages:
            uj = read_int(path)
            if uj is None:
                return None
            now = time.monotonic()
            prev = self._last.get(path)
            self._last[path] = (uj, now)
            if prev is None:                # 首次只建立基线
                baseline = True
                continue
            d = uj - prev[0]
            if d < 0:                       # 计数器满 max_energy_range 后回绕
                d += rng
            if d < 0 or d > rng * 0.5:      # 归零或异常跳变，丢弃本轮
                return None
            dt = now - prev[1]
            if dt <= 0.05:
                return None
            total_uj += d
            dt_min = dt if dt_min is None else min(dt_min, dt)
        if baseline or dt_min is None:
            return None
        w = total_uj / dt_min / 1e6
        if not (POWER_W_MIN <= w <= POWER_W_MAX):
            return None
        return round(w, 1)

    def _read_amd_energy(self):
        """多个套接字 Esocket 能量求和差分 = 总封装功耗（AMD 真实源）。"""
        total_w = 0.0
        got = False
        for path, rng in self.amd_sockets:
            w = energy_watts_delta(path, rng, self._amd_last)
            if w is not None:
                total_w += w
                got = True
        return round(total_w, 1) if got else None

    def _read_ppt(self):
        v = read_int(self.ppt_path)
        if not v:
            return None
        w = v / 1e6
        if not (POWER_W_MIN <= w <= POWER_W_MAX):
            return None
        # 该传感器本身是滑动平均且抖动大，轻度平滑
        self._ema = w if self._ema is None else self._ema * 0.4 + w * 0.6
        return round(self._ema, 1)

    def _model(self, usage):
        """P = 空闲 + (满载 − 空闲) × 使用率。没有传感器时的最优近似。"""
        u = 0.0 if usage is None else max(0.0, min(100.0, float(usage)))
        w = self.idle_w + (self.peak_w - self.idle_w) * u / 100.0
        self._ema = w if self._ema is None else self._ema * 0.5 + w * 0.5
        return round(self._ema, 1)


# --------------------------------------------------------------------------
# 硬盘功耗
#
# 为什么必须单独算：RAPL 的 package 域只覆盖 CPU 封装（核心 + 核显 + SoC），
# 硬盘挂在 PCIe/SATA 上，能耗完全不在里面。NVMe 的 hwmon 一般只暴露温度
# （本机 samsung PM981 只有 temp1~3），没有 power1_input，所以拿不到真实功耗，
# 只能按「盘型」测算。
#
# 口径：每块识别到的盘一律按该盘型的工作状态（满载）功耗计入，不再按 IO 占空比
#   在空闲与满载之间插值。原因：外部功率计读数比旧口径高 5~6W，说明设备实际工作
#   时盘很少真正落到 datasheet 的浅待机，按待机值打底会系统性低估。改为恒取工作
#   状态值后，合计偏"保守偏高"，对"仅供参考"的定位更合适，也更好解释。
#
# 多盘：list_disks() 枚举到的每一块盘都独立计入并求和，盘型不同时逐块取各自档位；
#   运行中新插入的盘由 _refresh() 定时补登，不会被漏计。
#
# 各盘型的取值来自厂商 datasheet 与实测常见区间，取工作状态下的典型值。
# --------------------------------------------------------------------------
DISK_SKIP_PREFIX = ("loop", "ram", "zram", "dm-", "md", "nbd", "sr", "fd")

DISK_PROFILE = {
    # type: (工作状态 W, 显示名)
    "nvme": (5.5, "M.2 NVMe SSD"),
    "ssd":  (2.8, "SATA SSD"),
    "hdd":  (9.5, "机械硬盘"),
    "emmc": (1.2, "eMMC / 存储卡"),
    # 4.36：USB 闪存盘 / 读卡器。USB 桥后面的盘内核拿不到转速，queue/rotational
    # 一直是默认值 1，旧逻辑据此把 U 盘判成机械盘，还按 9.5W 计入整机功耗
    # （测试盒实测：闪迪 3.2Gen1 系统盘显示「机械」）。满载典型 0.5~1W。
    "usb":  (0.8, "U 盘 / 存储卡"),
}


def list_disks():
    """枚举真实磁盘，返回名称列表。

    Linux 走 /sys/block（跳过 loop/ram/zram/dm/md/nbd/sr 与 eMMC 硬件分区）；
    Windows 走 Get-PhysicalDisk，每块物理盘一条，不会把分区算成多块盘。
    """
    if IS_WIN:
        return win_disk_names()
    out = []
    for d in sorted(glob.glob("/sys/block/*")):
        name = os.path.basename(d)
        if name.startswith(DISK_SKIP_PREFIX):
            continue
        # eMMC 的 boot0/boot1/rpmb 是同一颗芯片的硬件分区，不是独立磁盘：
        # 不排除会把一块 eMMC 算成 3~4 块，功耗与「×N」都会翻倍
        if re.match(r"mmcblk\d+(?:boot\d+|rpmb)$", name):
            continue
        size = read_int(os.path.join(d, "size"), 0)
        if not size:                     # 空设备（无介质读卡器等）
            continue
        out.append(name)
    return out


def _disk_removable(name):
    """块设备的「可移动介质」位（SCSI INQUIRY 的 RMB）：U 盘 / 读卡器为 1，硬盘为 0。"""
    return read_text("/sys/block/%s/removable" % name, "").strip() == "1"


def disk_transport(name):
    """盘挂在哪条总线上：usb / sata / nvme / mmc / virtio / scsi；认不出返回空串。

    看 /sys/block/<name> 的真实路径：USB 桥、AHCI 端口、NVMe 控制器各有固定层级，
    不依赖 lsblk 的 TRAN 列（精简系统未必带 lsblk）。
    """
    try:
        p = os.path.realpath("/sys/block/%s" % name).lower()
    except (OSError, ValueError):
        return ""
    if name.startswith("nvme") or "/nvme/" in p:
        return "nvme"
    if name.startswith("mmcblk") or "/mmc" in p:
        return "mmc"
    if re.search(r"/usb\d+/", p):
        return "usb"
    if re.search(r"/ata\d+/", p):
        return "sata"
    if "virtio" in p:
        return "virtio"
    if "/host" in p:
        return "scsi"
    return ""


def disk_type(name):
    """M.2/PCIe NVMe / SATA SSD / 机械盘 / eMMC / U 盘 判定。

    4.36：sd* 先看可移动位。USB 桥后面的盘内核拿不到转速，queue/rotational 一律是
    默认值 1，旧逻辑据此把 U 盘判成机械盘（测试盒实测：闪迪 3.2Gen1 系统盘显示「机械」，
    还按机械盘功耗计入整机）。可移动位为 1 的 sd* 只有 U 盘 / 读卡器，硬盘（含 USB
    硬盘盒里的盘）报 0；剩下的再用 rotational 分机械 / 固态，USB 这一路补问一次
    ATA IDENTIFY，把「硬盘盒里的固态」从默认的机械盘里分出来。
    """
    if IS_WIN:
        return _WIN_DISK_META.get(name, {}).get("type", "ssd")
    if name.startswith("nvme"):
        return "nvme"
    if name.startswith("mmcblk"):
        return "emmc"
    if _disk_removable(name):
        return "usb"
    if read_text("/sys/block/%s/queue/rotational" % name, "").strip() == "1":
        if disk_transport(name) == "usb" and _sat_kind(name) == "ssd":
            return "ssd"
        return "hdd"
    return "ssd"                         # rotational=0 的 sd* 即固态（SATA/SAS/USB）


def disk_model(name):
    if IS_WIN:
        return _WIN_DISK_META.get(name, {}).get("model", "")
    dev = "/sys/block/%s/device" % name
    for fn in ("model", "name"):
        v = read_text(os.path.join(dev, fn), "").strip()
        if v:
            return re.sub(r"\s+", " ", v)
    return ""


_HDPARM_CACHE = {}      # (盘名, 扇区数, 型号) → hdparm -I 输出；每块盘进程内只跑一次
_SAT_KIND = {}          # 同一把键 → "ssd" / "hdd" / ""（判不出来）


def _disk_hdparm(name):
    """ATA IDENTIFY（hdparm -I）的输出；没有 hdparm / 盘不支持时为空串。

    直连 SATA 盘必答；USB 桥要支持 SAT 透传才答，不支持的桥（闪迪 U 盘 测试盒实测）
    返回一份全 0 的假数据——里面读不出任何有效字段，调用方的正则一律落空。
    """
    key = (name, read_int("/sys/block/%s/size" % name, 0), disk_model(name))
    if key not in _HDPARM_CACHE:
        _HDPARM_CACHE[key] = _hw_cmd(["hdparm", "-I", "/dev/%s" % name], 3)
    return _HDPARM_CACHE[key]


def _sat_kind(name):
    """USB 桥后面的盘是机械还是固态：靠 ATA IDENTIFY 里的转速字段区分。

    支持 SAT 透传的桥会给出 "Rotation Rate: 7200" 或 "Rotation Rate: Solid State
    Device"；不支持的桥只有全 0 假数据，什么都判不出来，返回空串（按原口径算机械）。
    """
    key = (name, read_int("/sys/block/%s/size" % name, 0), disk_model(name))
    if key not in _SAT_KIND:
        out = _disk_hdparm(name) or ""
        kind = ""
        if re.search(r"Rotation\s+Rate:\s*Solid\s+State", out):
            kind = "ssd"
        elif re.search(r"Rotation\s+Rate:\s*\d{3,6}", out):
            kind = "hdd"
        _SAT_KIND[key] = kind
    return _SAT_KIND[key]


def read_diskstats():
    """返回 {设备名: io_ticks}。分区条目也一并返回，由调用方按整盘名取值。"""
    out = {}
    text = read_text("/proc/diskstats", "")
    for line in text.splitlines():
        f = line.split()
        if len(f) < 13:
            continue
        try:
            out[f[2]] = int(f[12])       # 第 13 字段 = io_ticks(ms)
        except ValueError:
            continue
    return out


def disk_power_sensor_path(name):
    """从块设备向上找其 hwmon 下的即时功率传感器，返回 power*_(input|average) 路径或 None。

    仅部分 NVMe / 企业级盘在 hwmon 暴露 power1_input；绝大多数消费级盘没有，
    此时返回 None，调用方退回盘型估算。从 /sys/block/<name>/device 逐级向上找 hwmon
    子目录（NVMe 的功耗节点挂在控制器/PCI 设备的 hwmon 下）。
    """
    base = "/sys/block/%s/device" % name
    cur = os.path.realpath(base) if os.path.exists(base) else None
    seen = set()
    for _ in range(6):
        if not cur or cur in seen or cur == "/":
            break
        seen.add(cur)
        hw = os.path.join(cur, "hwmon")
        if os.path.isdir(hw):
            try:
                subs = sorted(os.listdir(hw))
            except OSError:
                subs = []
            for h in subs:
                for ch in hwmon_power_sensors(os.path.join(hw, h)):
                    return ch["path"]
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return None


class DiskPower(object):
    """每块盘按盘型的工作状态功耗计入，多盘求和；IO 占用仅用于展示。"""

    def __init__(self, interval=1.0):
        self.interval = float(interval)
        self.disks = []
        self._refresh()
        self.watt = self._total() if self.disks else None
        self.busy = 0.0
        self._prev = None                # (ticks 字典, monotonic)
        self._last_scan = time.monotonic()
        # 先建基线，首个采样点即可出 busy
        ticks = read_diskstats()
        if ticks:
            self._prev = (ticks, time.monotonic())

    def _refresh(self):
        """登记当前所有块设备；热插拔新增的盘在此补登，避免漏算功耗。"""
        known = set(d["name"] for d in self.disks)
        for name in list_disks():
            if name in known:
                continue
            t = disk_type(name)
            self.disks.append({
                "name": name,
                "type": t,
                "type_label": DISK_PROFILE[t][1],
                "model": disk_model(name),
                "real_path": disk_power_sensor_path(name),   # 真实功耗传感器路径
                "power_real": None,
                "real": False,
            })

    def _read_real(self):
        """刷新每块盘的真实功耗传感器读数；读到值的盘标记 real，覆盖估算。"""
        for d in self.disks:
            p = d.get("real_path")
            w = None
            if p:
                v = read_int(p)
                if v:
                    ww = v / 1e6
                    w = ww if (POWER_W_MIN <= ww <= POWER_W_MAX) else None
            d["power_real"] = w
            d["real"] = w is not None

    def _total(self):
        """多盘逐一累加：有真实传感器读数用真实值，否则用盘型工作状态估算。"""
        s = 0.0
        for d in self.disks:
            s += d["power_real"] if d.get("power_real") is not None \
                else DISK_PROFILE[d["type"]][0]
        return round(s, 1)

    def sample(self):
        try:
            now = time.monotonic()
            if now - self._last_scan >= 30.0:      # 30 秒重扫一次，接上新盘
                self._last_scan = now
                self._refresh()
            # 先刷新各盘真实传感器读数，再求和（无实读的盘用盘型估算）
            self._read_real()
            self.watt = self._total() if self.disks else None
            if self.watt is None:
                return

            ticks = read_diskstats()
            if not ticks:
                return
            if self._prev is None:
                self._prev = (ticks, now)
                return
            prev_ticks, prev_t = self._prev
            self._prev = (ticks, now)
            dt = now - prev_t
            if dt <= 0.05:
                return

            busy_max = 0.0
            for d in self.disks:
                cur = ticks.get(d["name"])
                old = prev_ticks.get(d["name"])
                if cur is None or old is None:
                    continue
                delta = cur - old
                if delta < 0:                                 # 计数器归零
                    delta = 0
                busy = max(0.0, min(1.0, delta / (dt * 1000.0)))
                busy_max = max(busy_max, busy)
            self.busy = busy_max
        except Exception as exc:
            print("[warn] disk power error: %r" % (exc,), file=sys.stderr)
            self.watt = None

    def info(self):
        types = []
        for d in self.disks:
            if d["type_label"] not in types:
                types.append(d["type_label"])
        if not self.disks:
            type_label = "未识别"
        elif len(types) == 1:
            type_label = types[0] if len(self.disks) == 1 else \
                "%s ×%d" % (types[0], len(self.disks))
        else:
            type_label = " + ".join(types)
        return {
            "count": len(self.disks),
            "type": self.disks[0]["type"] if len(self.disks) == 1 else (
                "mixed" if self.disks else "none"),
            "type_label": type_label,
            "model": self.disks[0]["model"] if len(self.disks) == 1 else "",
            "names": [d["name"] for d in self.disks],
            # 逐盘明细：型号 / 盘型 / 该盘计入的功耗（工作状态）
            "items": [{
                "name": d["name"],
                "type": d["type"],
                "type_label": d["type_label"],
                "model": d["model"],
                "power": d["power_real"] if d.get("power_real") is not None
                         else DISK_PROFILE[d["type"]][0],
                "real": bool(d.get("real")),
            } for d in self.disks],
            "power": self.watt,
            "busy": round(self.busy * 100, 1),
            "supported": bool(self.disks),
        }


# --------------------------------------------------------------------------
# 内存功耗
#
# 为什么必须单独算：本机 RAPL 只暴露 package-0 与 core 两个域
# （/sys/class/powercap/intel-rapl:0 与 :0:0，没有 dram 域），AMD 的 package 能量
# 是 SoC die（核心 + 核显 + fabric）的功耗，**不含 DRAM 颗粒的 VDD 供电**。所以内存
# 功耗不在 CPU 那一项里，要么单独加，要么整机永远偏小一块。
#
# 真实数据（能读的全读）：SMBIOS Type 17 —— 槽位/通道、容量、内存类型、速率、
# 配置电压、型号、颗粒厂商。本机没有 dmidecode，直接解析
# /sys/firmware/dmi/entries/17-*/raw（二进制按 SMBIOS 3.x 布局解）。
# Type 16 用来取物理槽位总数，Type 3 取机箱类型（区分迷你主机/台式/笔记本）。
#
# 读不到真实功耗的原因（本机逐项验证过）：
#   * 无 RAPL dram 域（AMD 平台普遍如此，Intel 的 dram 域才有）
#   * 无 spd5118 / ee1004 的 hwmon（DIMM 温度/功耗节点不存在）
#   * 无 i2c-tools、python 无 smbus，SPD 里本来也只有时序参数，没有功耗值
#
# 测算模型（两档，不做连续插值，避免制造精度假象）：
#   待机 P_idle   = idle_base + idle_per_gb × GB          （刷新 + 待机电流）
#   工作 P_active = P_idle + dyn × (f / f_ref) × (V / V_ref)²
#   其中 dyn = active_base + active_per_gb × GB − P_idle
# 依据：公开实测汇总（单条 DDR4-3200 8GB：待机 0.4W / 负载 2.0–2.5W；
#   单条 DDR5-4800 16GB：待机 0.6W / 负载约 3W），按容量线性、动态部分按 f·V²
#   缩放——这是 CMOS 动态功耗的物理关系，比拍一个固定瓦数可解释。
# --------------------------------------------------------------------------
DMI_ENTRIES = "/sys/firmware/dmi/entries"

MEM_TYPE_LABEL = {
    0x18: "DDR3", 0x1A: "DDR4", 0x1B: "LPDDR", 0x1C: "LPDDR2", 0x1D: "LPDDR3",
    0x1E: "LPDDR4", 0x1F: "NVDIMM", 0x22: "DDR5", 0x23: "LPDDR5", 0x24: "HBM3",
}

# 形态码按 SMBIOS 规范（DSP0134 §7.18）：0x09 = DIMM，0x0D = SO-DIMM，0x10 / 0x12 = 板载
# 颗粒（Die）。4.36 纠正：旧表写成 0x08=DIMM、0x0C=SO-DIMM，整体错位一位，规范的 0x09
# 反而查不到——测试盒（技嘉 B450M GAMING）因此显示「形态未知」。UM790Pro 实测的 0x0D 就是
# SO-DIMM，与规范一致。另保留 0x15 = 板载（早期样本里见过的写法）。
MEM_FORM = {
    0x09: ("dimm", "台式机 DIMM"),
    0x0D: ("sodimm", "笔记本 SO-DIMM"),
    0x0B: ("soldered", "板载颗粒"),
    0x10: ("soldered", "板载颗粒"),
    0x12: ("soldered", "板载颗粒"),
    0x15: ("soldered", "板载内存"),
    0x02: ("unknown", "形态未知"),
}

# 标准速率（MT/s）：JEDEC 各代 + 常见 XMP/EXPO 档位。只用来判断一个 16 位字段
# 「像不像内存速率」——防止把电压值（1000~1650 mV）误当成速率。
_MEM_SPEEDS = (400, 533, 667, 800, 1066, 1333, 1600, 1866, 2133, 2400, 2666, 2800,
               2933, 3000, 3066, 3200, 3333, 3466, 3600, 3733, 3800, 4000, 4133,
               4200, 4266, 4400, 4600, 4800, 5000, 5200, 5600, 6000, 6400, 6800,
               7200, 7600, 8000, 8400, 8800)

# type: (参考速率 MT/s, 参考电压 V, 待机基数 W, 待机每 GB W, 工作基数 W, 工作每 GB W)
MEM_PROFILE = {
    "DDR5":   (4800, 1.10, 0.15, 0.028, 1.10, 0.120),
    "LPDDR5": (6400, 1.05, 0.10, 0.020, 0.55, 0.090),
    "DDR4":   (3200, 1.20, 0.12, 0.035, 0.85, 0.150),
    "LPDDR4": (4266, 1.10, 0.08, 0.018, 0.45, 0.080),
    "DDR3":   (1600, 1.50, 0.15, 0.030, 0.80, 0.130),
}
MEM_PROFILE_DEFAULT = MEM_PROFILE["DDR4"]

# --------------------------------------------------------------------------
# 内存品牌：SMBIOS「厂商」字段有两种极端写法
#   1. 正常写名字：Samsung / Kingston / SK Hynix / 金百达 ……
#   2. 只写 JEDEC 厂商号：Windows 上常看到 "0x0B92" 这种
# 第 2 种按 JEP106 的 (bank, device) 二元组查表。厂商号高字节的 bit7 是
# bank 标志位（0x8B 与 0x0B 是同一个 bank 11），所以查表时先 & 0x7F。
# 表覆盖常见品牌，查不到就返回空串——显示「—」比猜一个牌子好。
# --------------------------------------------------------------------------
_JEDEC_BRAND = {
    (0, 0x2C): "美光", (0, 0xCE): "三星", (0, 0xAD): "SK 海力士",
    (1, 0x98): "金士顿", (2, 0x9E): "海盗船", (5, 0x9B): "英睿达",
    (4, 0xCD): "芝奇", (11, 0x92): "金百达", (8, 0x13): "光威",
    (10, 0x76): "雷克沙", (10, 0x6B): "宏碁", (9, 0xA2): "铭瑄",
    (7, 0x46): "光威", (7, 0xEF): "力积",
}

_MFR_SUFFIX = re.compile(
    r"\s*(co\.?,?\s*ltd\.?|ltd\.?|technology|technologies|semiconductor|"
    r"international|inc\.?|corp\.?|corporation|company|gmbh)\s*$", re.I)

# 固件里大量出现这些占位串，等于没写：一律当作「未识别」
_BAD_VENDOR = {
    "unknown", "n/a", "na", "none", "null", "default string", "not specified",
    "to be filled by o.e.m.", "to be filled by oem", "o.e.m.", "oem",
    "system manufacturer", "system product name", "chassis manufacture",
    "chassis manufacturer", "base board product name", "未识别", "未知",
}


def _strip_legal(s):
    """剥掉 "Co., Ltd." / "Technology" 这类法律与行业后缀，留下品牌主体。"""
    out = (s or "").strip()
    for _ in range(3):
        nxt = _MFR_SUFFIX.sub("", out).strip(" ,.")
        if nxt == out or not nxt:
            break
        out = nxt
    return out

_MFR_ALIAS = {
    "samsung": "三星", "samsung electronics": "三星",
    "sk hynix": "SK 海力士", "hynix": "SK 海力士", "skhynix": "SK 海力士",
    "micron": "美光", "micron technology": "美光",
    "crucial": "英睿达", "kingston": "金士顿", "corsair": "海盗船",
    "g.skill": "芝奇", "gskill": "芝奇", "adata": "威刚", "a-data": "威刚",
    "kingbank": "金百达", "gloway": "光威", "team": "十铨",
    "teamgroup": "十铨", "apacer": "宇瞻", "lexar": "雷克沙",
    "acer": "宏碁", "maxsun": "铭瑄", "patriot": "博帝",
    "netac": "朗科", "biwin": "佰维", "kingbox": "劲芯",
}


def mem_brand(raw):
    """把 SMBIOS 的厂商字段翻成可读品牌；认不出返回空串。"""
    s = (raw or "").strip()
    if not s:
        return ""
    m = re.match(r"^0x([0-9a-fA-F]{2})([0-9a-fA-F]{2})$", s)
    if m:
        return _JEDEC_BRAND.get((int(m.group(1), 16) & 0x7F,
                                 int(m.group(2), 16)), "")
    if re.match(r"^[0-9a-fA-F]{4}$", s) and not re.search(r"[G-Zg-z]", s):
        return _JEDEC_BRAND.get((int(s[:2], 16) & 0x7F, int(s[2:], 16)), "")
    low = s.lower()
    if low in _BAD_VENDOR:
        return ""
    if low in _MFR_ALIAS:
        return _MFR_ALIAS[low]
    cleaned = _strip_legal(s)
    low = cleaned.lower()
    if low in _MFR_ALIAS:
        return _MFR_ALIAS[low]
    if low in _BAD_VENDOR:
        return ""
    return cleaned if re.search(r"[A-Za-z\u4e00-\u9fa5]", cleaned) else ""


# 厂商字段经常是 "Unknown"（整机厂填的），但料号前缀是厂商自己的编号：
# 实测 x86 盒子（UM790Pro）Manufacturer="Unknown"、PartNumber="CT8G48C40S5.M4A1"
# ——CT 就是 Crucial。只在厂商字段解析不出时才用，命中不了照样留空。
_PART_BRAND = (
    ("CT", "英睿达"), ("KVR", "金士顿"), ("KF", "金士顿"), ("KCP", "金士顿"),
    ("KHX", "金士顿"), ("HX", "HyperX"),
    ("CMK", "海盗船"), ("CMH", "海盗船"), ("CMS", "海盗船"), ("CMD", "海盗船"),
    ("F4-", "芝奇"), ("F5-", "芝奇"),
    ("HMA", "SK 海力士"), ("HMC", "SK 海力士"), ("HMT", "SK 海力士"),
    ("M378", "三星"), ("M471", "三星"), ("M323", "三星"), ("M321", "三星"),
    ("MT", "美光"), ("AD4", "威刚"), ("AD5", "威刚"),
)


def mem_brand_from_part(part):
    """按料号前缀猜厂商（仅厂商字段为空时使用）；认不出返回空串。"""
    p = (part or "").strip().upper()
    if not p:
        return ""
    for pre, brand in _PART_BRAND:
        if p.startswith(pre):
            return brand
    return ""


def _smbios_raw(entry):
    try:
        with open(os.path.join(DMI_ENTRIES, entry, "raw"), "rb") as f:
            return f.read()
    except OSError:
        return b""


def _smbios_strings(raw):
    """从格式化区之后取 NUL 分隔的字符串集合，索引从 1 开始。"""
    if len(raw) < 3:
        return []
    i = raw[1]                       # 格式化区长度
    out = []
    while i < len(raw):
        if raw[i] == 0 and (i + 1 >= len(raw) or raw[i + 1] == 0):
            break
        j = raw.find(b"\x00", i)
        if j < 0:
            out.append(raw[i:].decode("utf-8", "replace"))
            break
        out.append(raw[i:j].decode("utf-8", "replace"))
        i = j + 1
    return out


def _u16(raw, off):
    if off + 2 > len(raw):
        return 0
    return raw[off] | (raw[off + 1] << 8)


def _u32(raw, off):
    if off + 4 > len(raw):
        return 0
    return (raw[off] | (raw[off + 1] << 8) | (raw[off + 2] << 16)
            | (raw[off + 3] << 24))


def mem_slots():
    """物理内存槽位总数（SMBIOS Type 16）；读不到返回 None。"""
    raw = _smbios_raw("16-0")
    if len(raw) < 0x10:
        return None
    n = _u16(raw, 0x0D)
    return n if 0 < n < 64 else None


def mem_modules():
    """解析 SMBIOS Type 17，返回每根内存的真实参数。"""
    mods = []
    for d in sorted(glob.glob(os.path.join(DMI_ENTRIES, "17-*"))):
        try:
            with open(os.path.join(d, "raw"), "rb") as f:
                raw = f.read()
        except OSError:
            continue
        if len(raw) < 0x15:
            continue
        strs = _smbios_strings(raw)

        def s(idx):
            return strs[idx - 1].strip() if 0 < idx <= len(strs) else ""

        size = _u16(raw, 0x0C)
        if size == 0xFFFF or size == 0:        # 未安装 / 未知
            continue
        if size == 0x7FFF:                     # 用扩展容量字段（MB）
            mb = _u32(raw, 0x1C)
        elif size & 0x8000:                    # bit15 = 1，单位 KB
            mb = (size & 0x7FFF) // 1024
        else:
            mb = size
        if mb <= 0:
            continue

        code = raw[0x12]
        label = MEM_TYPE_LABEL.get(code, "未知类型")
        form_code = raw[0x0E]
        form, form_label = MEM_FORM.get(form_code, ("unknown", "形态未知"))
        if form == "unknown" and label.startswith("LPDDR"):
            form, form_label = "soldered", "板载内存"

        speed_rated = _u16(raw, 0x15)                   # 额定（最大）速率
        # 4.36：配置速率 / 配置电压按规范在 0x1C / 0x22（布局同 dmidecode：0x1B
        # Attributes、0x1C Configured Speed、0x1E/0x20/0x22 Min/Max/Configured Voltage）。
        # 旧代码读的 0x20 / 0x24 其实是 测试盒这块技嘉固件自己的偏移——它把这组字段整体
        # 后移了 4 字节（0x1C–0x1F 留 0），换一块按规范填的板子会把电压当速率读出来。
        # 这里先按规范读；规范位置无效、而 0x20 恰好是个不高于额定值的标准档位时，
        # 才认定是这种错位固件并换偏移。
        cfg = _u16(raw, 0x1C)
        shifted = False
        if not _mem_speed_ok(cfg):
            alt = _u16(raw, 0x20)
            if alt and _mem_speed_ok(alt) and (not speed_rated or alt <= speed_rated + 2):
                cfg, shifted = alt, True
        speed = cfg or speed_rated                    # 优先配置后实际速率
        mv = _u16(raw, 0x26 if shifted else 0x22)     # 配置电压
        volt = round(mv / 1000.0, 2) if 500 <= mv <= 2000 else \
            MEM_PROFILE.get(label, MEM_PROFILE_DEFAULT)[1]

        # 规范里 Type 17 还给了缓冲类型 / Rank 数 / 数据位宽，系统信息面板逐根显示用。
        # Type Detail bit13 = Registered，bit14 = Unbuffered；Attributes 低 4 位 = Rank 数。
        detail = _u16(raw, 0x13)
        ranks = (raw[0x1B] & 0x0F) if len(raw) > 0x1B else 0
        if form == "dimm":
            form_short = "RDIMM" if detail & 0x2000 else (
                "UDIMM" if detail & 0x4000 else "DIMM")
        elif form == "sodimm":
            form_short = "SO-DIMM"
        elif form == "soldered":
            form_short = "板载"
        else:
            form_short = ""

        mods.append({
            "slot": s(raw[0x10]) or "DIMM ?",
            "channel": s(raw[0x11]),
            "mb": mb,
            "type": label,
            "form": form,
            "form_label": form_label,
            "form_short": form_short,
            "speed": speed,
            "clk": speed,
            "speed_rated": speed_rated,
            "volt": volt,
            "part": s(raw[0x1A]),
            "mfr": s(raw[0x17]),
            "ranks": ranks,
            "width": _u16(raw, 0x0A),
        })
    return mods


def _mem_speed_ok(v):
    """16 位字段是不是一个可信的内存速率（标准档位 ±2 以内）。"""
    return bool(v) and any(abs(v - s) <= 2 for s in _MEM_SPEEDS)


def mem_ecc_label():
    """Type 16 的纠错方式：无 ECC / 奇偶校验 / ECC；读不到返回空串。"""
    raw = _smbios_raw("16-0")
    if len(raw) < 7:
        return ""
    return {0x03: "无 ECC", 0x04: "奇偶校验", 0x05: "ECC", 0x06: "ECC"}.get(raw[0x06], "")


def mem_module_power(mod):
    """单根内存的（待机 W, 工作 W）。"""
    prof = MEM_PROFILE.get(mod["type"], MEM_PROFILE_DEFAULT)
    f_ref, v_ref, i_base, i_gb, a_base, a_gb = prof
    gb = mod["mb"] / 1024.0
    idle = i_base + i_gb * gb
    dyn = (a_base + a_gb * gb) - idle
    if dyn < 0:
        dyn = 0.0
    f = mod["speed"] or f_ref
    fr = max(0.5, min(2.0, float(f) / f_ref))
    vr = (mod["volt"] / v_ref) if mod["volt"] else 1.0
    active = idle + dyn * fr * (vr ** 2)
    return round(idle, 2), round(active, 2)


class MemPower(object):
    """内存功耗：SMBIOS 真参数 + 两档（待机/工作）测算，多根求和。"""

    ACTIVE_CPU = 25.0        # CPU ≥ 25% 视为工作档
    IDLE_CPU = 15.0          # 回落到待机档需 < 15% 且持续 5 个采样点
    DWELL = 5

    def __init__(self, conf=None):
        self.conf = conf or {}
        self.slots = mem_slots()
        self.modules = mem_modules()
        self.ecc = mem_ecc_label()          # 4.36：Type 16 纠错方式，系统信息面板用
        self.src = "smbios"
        if IS_WIN:
            self.modules = win_mem_modules()
            self.src = "wmi" if self.modules else "smbios"
            if self.modules and not self.slots:
                self.slots = len(self.modules)
        if not self.modules:
            # 没有 DMI（非 x86 / 容器）时只能按 MemTotal 粗估
            self.modules = self._from_memtotal()
            self.src = "memtotal" if self.modules else "none"
        for m in self.modules:
            m["idle_w"], m["active_w"] = mem_module_power(m)
        self.idle_w, self.active_w = self._totals()
        self.state = "idle"
        self._idle_streak = 0
        self.watt = self.idle_w
        # 真实源：RAPL dram 域（Intel 平台有；AMD 通常没有，退回模型）
        self.dram_path, self.dram_rng = rapl_domain_path("dram")
        self._dram_last = {}
        self.real = False

    def _from_memtotal(self):
        mb = mem_total_mb()
        if not mb:
            return []
        # 没有 SMBIOS 就读不到代数（ARM 盒子的 LPDDR 根本不过 SMBIOS），
        # 这里留空让界面显示「—」——猜一个 DDR4 会误导。功耗模型仍按 DDR4 档位估算。
        return [{
            "slot": "MemTotal 推算", "channel": "", "mb": int(mb),
            "type": "", "form": "unknown", "form_label": "形态未知",
            "form_short": "", "ranks": 0, "width": 0,
            "speed": 0, "clk": 0, "speed_rated": 0, "volt": 0.0,
            "part": "", "mfr": "",
        }]

    def _totals(self):
        if not self.modules:
            return None, None
        return (round(sum(m["idle_w"] for m in self.modules), 1),
                round(sum(m["active_w"] for m in self.modules), 1))

    def sample(self, cpu_usage=None, playing=False):
        """按负载状态在两档之间切换（带回滞，避免边界抖动）。"""
        # RAPL dram 域真实读数优先：读到即用，覆盖功率估算
        if self.dram_path:
            w = energy_watts_delta(self.dram_path, self.dram_rng, self._dram_last)
            if w is not None:
                self.watt = w
                self.real = True
                return
            self.real = False
        if not self.modules:
            self.watt = None
            return
        busy = bool(playing) or (cpu_usage is not None
                                 and cpu_usage >= self.ACTIVE_CPU)
        if busy:
            self.state = "active"
            self._idle_streak = 0
        elif self.state == "active":
            self._idle_streak += 1
            if self._idle_streak >= self.DWELL and (
                    cpu_usage is None or cpu_usage < self.IDLE_CPU):
                self.state = "idle"
                self._idle_streak = 0
        self.watt = self.active_w if self.state == "active" else self.idle_w

    def info(self):
        types = []
        for m in self.modules:
            if m["type"] and m["type"] not in types:
                types.append(m["type"])
        forms = []
        for m in self.modules:
            if m["form_label"] not in forms:
                forms.append(m["form_label"])
        if not self.modules:
            type_label = "未识别"
        else:
            spd = sorted(set(m["speed"] for m in self.modules if m["speed"]))
            if not types and not spd:
                # 只靠 MemTotal 推算（ARM 盒子）：不要说成 DDR4
                type_label = "型号未知（无 SMBIOS）"
                if len(self.modules) > 1:
                    type_label += " ×%d" % len(self.modules)
            else:
                head = "/".join(types) if types else "内存"
                if spd:
                    head += "-" + str(spd[0])
                type_label = head + " " + " + ".join(forms)
                if len(self.modules) > 1:
                    type_label += " ×%d" % len(self.modules)
        # 代数 / 频率 / 品牌：卡片上直接读这三个短字段，不用前端再拆 type_label
        clks = sorted(set(m.get("clk") or m["speed"] for m in self.modules
                          if (m.get("clk") or m["speed"])))
        rated = sorted(set(m.get("speed_rated") or m["speed"] for m in self.modules
                           if (m.get("speed_rated") or m["speed"])))
        brands = []
        for m in self.modules:
            b = mem_brand(m.get("mfr")) or mem_brand_from_part(m.get("part"))
            if b and b not in brands:
                brands.append(b)
        return {
            "count": len(self.modules),
            "slots": self.slots,
            "total_mb": sum(m["mb"] for m in self.modules) or None,
            "type_label": type_label,
            "gen": "/".join(types) if types else "未识别",
            "clk": clks[-1] if clks else 0,
            "speed_rated": rated[-1] if rated else 0,
            "brand": " / ".join(brands),
            # 4.36：形态 / 纠错单独给，系统信息面板「形态」一行不再拿 type_label 凑
            "form_label": " + ".join(forms),
            "ecc": self.ecc,
            "form": (self.modules[0]["form"] if len(set(
                m["form"] for m in self.modules)) == 1 else "mixed") if self.modules else "none",
            "idle": self.idle_w,
            "active": self.active_w,
            "power": self.watt,
            "state": self.state,
            "src": "rapl_dram" if self.real else self.src,
            "sensors": self.raw_sensors(),
            "items": [{
                "slot": m["slot"], "channel": m["channel"], "mb": m["mb"],
                "type": m["type"], "speed": m["speed"],
                "clk": m.get("clk") or m["speed"],
                "speed_rated": m.get("speed_rated") or m["speed"],
                "volt": m["volt"], "brand": mem_brand(m.get("mfr")),
                "form_label": m["form_label"], "part": m["part"],
                "form_short": m.get("form_short", ""), "ranks": m.get("ranks", 0),
                "idle": m["idle_w"], "active": m["active_w"],
            } for m in self.modules],
            "supported": bool(self.modules),
        }

    def raw_sensors(self):
        if self.real:
            return [{"name": "rapl_dram", "label": "DRAM", "scope": "mem",
                     "w": self.watt, "real": True}]
        return []


# --------------------------------------------------------------------------
# Kodi 播放状态（JSON-RPC）
#
# 采集进程在 Kodi 外面，拿 Kodi 的播放状态有两条路（4.5 起两条都会走，自动切换）：
#
#   1. 命令桥（首选）—— Kodi 进程里那份 service.py 开的本机小端口（127.0.0.1:8097
#      起，被占依次往后），POST /jsonrpc 由它在 Kodi 自己的解释器里
#      xbmc.executeJSONRPC 执行。**不依赖 Kodi 的网页服务**：用户没开「允许通过
#      HTTP 控制 Kodi」、改了端口、给网页服务设了账号密码，都照常能用。
#      移植自 LE.Monitor 1.1.5 —— 它就是靠 xbmc.executeJSONRPC 连 Kodi 的，
#      所以不需要 8080（用户 2026-12-08 要求移植）。
#   2. Kodi 网页服务（退路）—— 127.0.0.1:8080/jsonrpc。桥还没起来（采集进程先于
#      Kodi 启动）或机器上是旧版 service.py 没有这条通道时走它，行为与 4.4 相同。
#
# 海报同理：桥的 /image?src=<urlencoded image://...> 用 xbmcvfs 读，退路是网页
# 服务的 /image/。手机端无法解析 image:// 协议，所以海报必须由本服务代理转发。
# --------------------------------------------------------------------------
KODI_RPC = "http://127.0.0.1:8080/jsonrpc"
KODI_IMAGE = "http://127.0.0.1:8080/image/"
KODI_TIMEOUT = 4.0
POSTER_CACHE_MAX = 8
BRIDGE_PORT0 = 8097                 # 与 service.BUILTIN_PORT 一致；被占依次往后试
BRIDGE_TRIES = 10
# 传输选择的状态：
#   pref   上次走通的那条（"bridge" / "web"），下次先试它 —— 稳态下每次调用只发一个请求
#   bridge 探到的桥端口（0 = 还没有）；Kodi 重启 / 换端口后一次连接失败就清掉重找
#   probed 上次找桥的时刻，找不到 5 秒内不再找（采集进程常先于 Kodi 启动）
#   norpc  桥在但回 404（机器上是旧版 service.py）—— 这段时间内直接走网页服务，
#          免得每次调用都白撞一下
#   deny    在桥上被回「没有权限」的方法名 —— 这些方法以后先走网页服务
JSONRPC_NO_PERMISSION = -32002       # Kodi JSON-RPC 的「Invalid permissions」
_RPC = {"pref": "bridge", "bridge": 0, "probed": 0.0, "norpc": 0.0, "deny": set()}

# 音乐统一使用这张内置通用封面（不依赖 Kodi，保证任何音乐场景都有图）
MUSIC_COVER = b"""<svg xmlns="http://www.w3.org/2000/svg" width="360" height="540" viewBox="0 0 360 540">
<defs>
<linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0%" stop-color="#1e3a5f"/><stop offset="52%" stop-color="#243b55"/>
<stop offset="100%" stop-color="#101b2d"/></linearGradient>
<linearGradient id="a" x1="0" y1="0" x2="0" y2="1">
<stop offset="0%" stop-color="#38bdf8" stop-opacity=".9"/>
<stop offset="100%" stop-color="#a78bfa" stop-opacity=".55"/></linearGradient>
</defs>
<rect width="360" height="540" fill="url(#g)"/>
<circle cx="180" cy="238" r="96" fill="none" stroke="#38bdf8" stroke-opacity=".16" stroke-width="1.4"/>
<circle cx="180" cy="238" r="72" fill="none" stroke="#a78bfa" stroke-opacity=".2" stroke-width="1.4"/>
<g fill="url(#a)">
<rect x="150" y="196" width="7" height="86" rx="3.5"/>
<rect x="168" y="176" width="7" height="106" rx="3.5"/>
<rect x="186" y="208" width="7" height="74" rx="3.5"/>
<rect x="204" y="188" width="7" height="94" rx="3.5"/>
</g>
<circle cx="153" cy="284" r="13" fill="#38bdf8"/>
<circle cx="207" cy="276" r="13" fill="#a78bfa"/>
<text x="180" y="374" fill="#8fa7c4" font-family="system-ui,-apple-system,sans-serif"
 font-size="15" letter-spacing="6" text-anchor="middle">NOW PLAYING</text>
<text x="180" y="402" fill="#4d6480" font-family="system-ui,-apple-system,sans-serif"
 font-size="11" letter-spacing="4" text-anchor="middle">MUSIC</text>
</svg>"""

KIND_LABEL = {
    "movie": "电影", "episode": "剧集", "song": "音乐",
    "musicvideo": "MV", "unknown": "媒体",
}

# --------------------------------------------------------------------------
# 文件夹播放：列表里只放视频 / 音频，其余（nfo / srt / jpg / zip / exe …）一律过滤

VIDEO_EXT = {
    ".mkv", ".mp4", ".m4v", ".avi", ".ts", ".m2ts", ".mts", ".mov", ".wmv",
    ".flv", ".webm", ".mpg", ".mpeg", ".vob", ".rmvb", ".rm", ".3gp", ".asf",
    ".ogm", ".ogv", ".divx", ".f4v", ".strm", ".bdmv", ".ifo", ".iso",
}
AUDIO_EXT = {
    ".mp3", ".flac", ".wav", ".aac", ".m4a", ".ogg", ".opus", ".wma", ".ape",
    ".dsf", ".dff", ".mka", ".ac3", ".dts", ".alac", ".aif", ".aiff", ".wv",
    ".tta", ".mpc", ".spx",
}
MEDIA_EXT = VIDEO_EXT | AUDIO_EXT

# 播放队列里 Kodi 明确认成媒体的类型；类型不明时退回按扩展名判断
MEDIA_TYPES = {"movie", "episode", "musicvideo", "song"}


def file_ext(path):
    """小写扩展名（含点）；无扩展名返回空串。"""
    name = (path or "").rstrip("/").rsplit("/", 1)[-1]
    i = name.rfind(".")
    return name[i:].lower() if i > 0 else ""


def natural_key(name):
    """文件名自然排序键：数字按数值比较（"第2集" 排在 "第10集" 之前）。"""
    parts = re.split(r"(\d+)", (name or "").lower())
    return [(1, int(x)) if x.isdigit() else (0, x) for x in parts]


def is_media_path(path):
    return file_ext(path) in MEDIA_EXT


def rpc_field(it, name):
    """取 Kodi 条目字段，兼容偶发的嵌套结构与字符串化数字。"""
    if not isinstance(it, dict):
        return None
    if name in it:
        return it[name]
    for key in ("episodedetails", "moviedetails", "result", "item", "details"):
        nested = it.get(key)
        if isinstance(nested, dict) and name in nested:
            return nested[name]
    return None


def field_int(value):
    """数字/数字字符串/带尾号文本 → int；缺失或异常返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        m = re.search(r"(\d+)\s*$", str(value))
        return int(m.group(1)) if m else None


def item_watched(it):
    """是否已播放：playcount 与 lastplayed 任一为有效记录即算已播。

    兼容缺失字段、空值、字符串数字及嵌套结构；Kodi 的 playcount
    在插件/网络源里常停在 0，lastplayed 才是实际播放记录。
    """
    pc = field_int(rpc_field(it, "playcount"))
    if pc and pc > 0:
        return True
    lp = rpc_field(it, "lastplayed")
    if isinstance(lp, (list, tuple)):
        lp = lp[0] if lp else ""
    if isinstance(lp, dict):
        lp = lp.get("lastplayed")
    if lp is None:
        return False
    text = str(lp).strip()
    return bool(text) and text.lower() not in (
        "0", "none", "null", "false", "0000-00-00", "0000-00-00 00:00:00")


def ep_order_key(it):
    """4.4：剧集排序键 —— 有季集号的按（季, 集）升序；没有的（未刮削：-1 / 空）
    保持原相对顺序排在最后。list.sort 是稳定排序。"""
    s = field_int((it or {}).get("season"))
    e = field_int((it or {}).get("episode"))
    if s is None or s < 0 or e is None or e <= 0:
        return (1, 0, 0)
    return (0, s, e)


def library_season_count(tvshowid, rows):
    """媒体库季数：优先 TVShowDetails.season，插件源失败时按正季号去重。"""
    if tvshowid:
        try:
            res = kodi_call("VideoLibrary.GetTVShowDetails", {
                "tvshowid": tvshowid, "properties": ["season"],
            }) or {}
            count = field_int(rpc_field(res, "season"))
            if count is not None:
                return max(0, count)
        except (KodiError, ValueError, OSError):
            pass
    seasons = set()
    for it in rows or []:
        s = field_int(rpc_field(it, "season"))
        if s is not None and s > 0:
            seasons.add(s)
    return len(seasons)


def pretty_name(path, title=""):
    """列表显示名：Kodi 标题可用就用，否则回退到解码后的真实文件名。

    插件源给的标题可能整条是查询串（``?action=play_user_pan&…``）或占位值，
    直接显示会变成一列 URL 参数，必须先挡掉再从 ``file`` 里取名字。
    """
    if not title_unusable(title):
        return (title or "").strip()
    name = source_basename(path)
    if not name:
        name = (path or "").rstrip("/").rsplit("/", 1)[-1]
    i = name.rfind(".")
    return name[:i] if i > 0 else name


# Kodi 对未刮削/插件源的文件常把 title 填成占位值，此时必须从文件名回退
_GENERIC_TITLES = {"unknown", "unknown video", "video", "untitled"}


def title_unusable(title):
    """标题是不是"不能直接显示"的值。

    115 巨库这类插件会把 URL 的查询串直接当 label 塞回来，例如
    ``?action=play_user_pan&provider=CLOUD115&file_id=…``；占位值
    （unknown / video …）同理。两者都应回退到真实文件名。
    """
    t = (title or "").strip()
    if not t:
        return True
    low = t.lower()
    if low in _GENERIC_TITLES:
        return True
    if "://" in low:
        return True
    if low.startswith("?") or low.startswith("action="):
        return True
    if "action=" in low and "&" in low:
        return True
    return False
# 只认 1900–2099 的四位年份，避免把 2160p、1080p 等规格数字当成年份
_YEAR_RE = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def _unquote_loop(name):
    """插件源常做多重 URL 编码；逐层解到稳定为止（最多 3 层）。"""
    for _ in range(3):
        nxt = urllib.parse.unquote(name)
        if nxt == name:
            break
        name = nxt
    return name


def norm_path(path):
    """把 Windows 反斜杠路径归成 posixpath / Kodi 都能处理的正斜杠形式。

    Kodi for Windows 的 ``Player.GetItem.file`` 常见写法是 ``D:\\Movies\\x.mkv``。
    posixpath 只认 ``/``：不归一的话 ``basename`` 会原样返回整条路径（标题变成
    "D:\\Movies\\…"），``dirname`` 返回空串（目录列表退化、海报复用永远不命中）。
    反斜杠也出现在 URL 的 ``file_name`` 参数里，所以调用方要各自归一。
    """
    s = (path or "").strip()
    return s.replace("\\", "/") if "\\" in s else s


def emby_eid_of(url):
    """从 Emby Next Gen 本地代理路径抽出 Emby 条目 id（4.37）。

    /http/(tvshows|movies)/<sid>/<lib>/<...>/<id>/...；ISO 的 udf:// 包装会先
    URL 解码再匹配。"""
    u = urllib.parse.unquote(str(url or ""))
    if "127.0.0.1:57342" in u or "localhost:57342" in u:
        m = re.search(r"/(?:tvshows|movies)/[^/]+/[^/]+/[^/]+/(\d+)(?:/|$)", u)
        if m:
            return m.group(1)
    return ""


def is_emby_gen_url(url):
    """是不是 Emby for Kodi Next Gen 自己起播的代理地址（4.37）。"""
    return bool(emby_eid_of(url))

def source_basename(path):
    """从本地路径或插件 URL 里取真实文件名（含解码 file_name 参数）。"""
    raw = norm_path(path)
    if not raw:
        return ""
    # Kodi 的 URL 头选项（…|Cookie=…&User-Agent=…）不属于文件名，先摘掉
    if "://" in raw and "|" in raw:
        raw = raw.split("|", 1)[0]
    if "://" in raw:
        try:
            parsed = urllib.parse.urlparse(raw)
            query = urllib.parse.parse_qs(parsed.query)
            for key in ("file_name", "filename", "file"):
                vals = query.get(key) or []
                if vals and vals[0]:
                    return _unquote_loop(vals[0]).rstrip("/").rsplit("/", 1)[-1].strip()
            raw = parsed.path
        except (ValueError, TypeError):
            raw = raw.rsplit("?", 1)[0]
    # 直链路径段本身也可能是 URL 编码（115 等 CDN 就是），必须解码后再显示
    name = _unquote_loop(posixpath.basename(raw.rstrip("/")))
    return posixpath.basename(norm_path(name)).strip()


def display_title(item):
    """完整片名：Kodi 标题优先，URL/占位/编码标题回退到解码后的真实文件名。"""
    item = item or {}
    title = (item.get("title") or item.get("label") or "").strip()
    if "%" in title:                           # 有的源给的是 URL 编码后的文件名
        title = _unquote_loop(title)
    # 整条 URL、查询串（?action=…&file_id=…）和占位标题都不能直接显示
    if title_unusable(title):
        title = source_basename(item.get("file") or item.get("path") or "")
    if title and file_ext(title) in MEDIA_EXT:
        title = title[:title.rfind(".")]       # 仅去扩展名，不截断正文
    return title or "未知内容"


def pan_title_of(item, pan_name):
    """115 直链播放时该显示的片名；不需要纠正时返回 ""。

    Kodi 对 ``file=`` 直链只会把 URL 里的文件名当 label，大文件走 /files/video
    时更是直接给 ``pickcode.m3u8``（现场日志：title = "<pickcode>.m3u8"）。
    这种情况用起播时记下的真实文件名替换；但媒体库里刮削好的片名不能动 ——
    115 的 .strm 也在媒体库里，别把「第一滴血」盖成「第一滴血.Rambo…2160P.mkv」。
    """
    if not pan_name:
        return ""
    real = source_basename(pan_name).strip()
    if not real:
        return ""
    if file_ext(real) in MEDIA_EXT:
        real = real[:real.rfind(".")]
    real = real.strip()
    if not real:
        return ""
    item = item or {}
    raw = (item.get("title") or item.get("label") or "").strip()
    if "%" in raw:                             # 直链文件名常是 URL 编码的
        raw = _unquote_loop(raw)
    if not raw or title_unusable(raw):
        return real
    fid = juku_file_id(item.get("file") or item.get("path") or "")
    if fid and raw.split(".")[0] == fid:
        return real
    # Kodi 把 URL 文件名原样当了标题（带不带扩展名两种情况都见过）
    base = source_basename(item.get("file") or item.get("path") or "")
    if base and raw in (base, base.rsplit(".", 1)[0]):
        return real
    return ""


def display_year(item):
    """年份：兼容 int / 年月日 / 中文年 / 文件名中的年份，统一返回四位字符串。"""
    item = item or {}
    for key in ("year", "premiered", "firstaired", "dateadded"):
        val = item.get(key)
        if val:
            found = _YEAR_RE.search(str(val))
            if found:
                return found.group()
    for key in ("file", "path", "label", "title"):
        val = item.get(key)
        if not val:
            continue
        if key in ("file", "path"):
            val = source_basename(val) or val
        found = _YEAR_RE.search(str(val))
        if found:
            return found.group()
    return ""

# Kodi 的 hdrtype 是枚举小写串，这里转成面板上显示的短标签
HDR_LABEL = {
    "dolbyvision": "杜比视界",
    "hdr10": "HDR10",
    "hdr10plus": "HDR10+",
    "hdr10+": "HDR10+",
    "hlg": "HLG",
    "technicolor": "HDR",
}
# 声道数 -> 常见叫法
CHANNEL_LABEL = {1: "1.0", 2: "2.0", 3: "2.1", 4: "4.0", 5: "5.0",
                 6: "5.1", 7: "6.1", 8: "7.1"}

PLAYER_IDLE = {
    "active": False, "kodi": True, "kind": "none", "kind_label": "空闲",
    "title": "", "subtitle": "", "detail": "",
    "paused": False, "position": 0, "duration": 0, "progress": 0.0,
    "poster_key": "", "poster_missing": False, "poster_token": "",
    "poster_cand_count": 0, "poster_busy": False, "media": "none",
    "has_prev": False, "has_next": False,
    "queue_pos": 0, "queue_size": 0,
    # 当前音轨 / 字幕（只给下标，供播放卡底部两个选择框跟随播放器状态）
    "aidx": None, "sidx": None, "sub_on": False, "track_key": "",
    # 规格徽标（电影 / 剧集）
    "rating": None, "hdr": "", "res": "", "channels": "",
    # 4.7：副标题后面的媒体信息、播音频时的音量（空闲时都没有）
    "mi": None, "volume": None,
    # 影片元数据与简介（电影）
    "meta": None, "plot": "",
    # 正在播放区域下方的列表：episode=待看剧集，folder=文件夹里的视频/音频
    "list_mode": "",
    "eps": [], "ep_total": 0, "ep_unplayed": 0, "ep_seasons": 0,
}

# 一次往 Kodi 队列里塞多少条：Playlist.Add 每条约 16ms，上千条要十几秒。
# 超过这个量只入队当前项附近的窗口（列表照旧完整，越界时按需重建窗口）。
MAX_QUEUE = 150


def stream_specs(item):
    """从 streamdetails 里取分辨率 / HDR / 声道。

    分辨率只归一到 "4K" 或 "1080P"（按需求不展示 3840x2160 这类完整参数），
    无法判定的返回空串，界面就不显示这一项，避免给出错误信息。
    """
    sd = (item or {}).get("streamdetails") or {}
    vids = sd.get("video") or []
    auds = sd.get("audio") or []
    res = hdr = ch = ""

    if vids:
        v = vids[0] or {}
        try:
            w = int(v.get("width") or 0)
            h = int(v.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0
        # 宽银幕会把有效高度裁掉，所以宽高任一达标即认定为该档
        if w >= 3400 or h >= 1900:
            res = "4K"
        elif w >= 1700 or h >= 950:
            res = "1080P"

        raw = str(v.get("hdrtype") or "").strip().lower()
        hdr = HDR_LABEL.get(raw, raw.upper()) if raw else "SDR"

    if auds:
        a = auds[0] or {}
        try:
            n = int(a.get("channels") or 0)
        except (TypeError, ValueError):
            n = 0
        if n > 0:
            ch = CHANNEL_LABEL.get(n, "%d.0" % n)

    return res, hdr, ch


# Kodi 的编码名 → 播放卡上的短名字（4.7，用户 2026-12-09：副标题后面加媒体信息）。
# TrueHD / DTS / DTS-HD / DD 是用户点名的写法；表里没有的原样大写。
AUDIO_SHORT = {
    "ac3": "DD", "eac3": "DD+", "eac3_atmos": "DD+ Atmos", "eac3_ddp_atmos": "DD+ Atmos",
    "truehd": "TrueHD", "mlp": "TrueHD", "truehd_atmos": "TrueHD Atmos",
    "dca": "DTS", "dts": "DTS", "dtshd": "DTS-HD", "dtshd_ma": "DTS-HD",
    "dtshd_hra": "DTS-HD", "dtshd_ma_x": "DTS:X", "dtshd_ma_x_imax": "DTS:X",
    "aac": "AAC", "aac_latm": "AAC", "alac": "ALAC", "flac": "FLAC",
    "mp1": "MP1", "mp2": "MP2", "mp3": "MP3", "mp3float": "MP3",
    "opus": "Opus", "vorbis": "Vorbis", "ogg": "Vorbis", "ape": "APE",
    "wavpack": "WavPack", "wmapro": "WMA", "wmav2": "WMA",
    "cdda": "PCM", "wav": "PCM", "aif": "AIFF", "aifc": "AIFF", "aiff": "AIFF",
}
VIDEO_SHORT = {"hevc": "H.265", "h265": "H.265", "avc": "H.264", "h264": "H.264",
               "av1": "AV1", "vp8": "VP8", "vp9": "VP9",
               "mpeg2video": "MPEG-2", "mpeg2": "MPEG-2", "mpeg4": "MPEG-4", "xvid": "MPEG-4"}
RES_SHORT = {"8k": "8K", "4k": "4K", "uhd": "4K", "2160": "4K", "2160p": "4K",
             "1080": "1080P", "1080p": "1080P", "720": "720P", "720p": "720P",
             "576": "576P", "576p": "576P", "480": "480P", "480p": "480P"}

# 播放卡的媒体信息读的是 Kodi 的实时信息标签（XBMC.GetInfoLabels）。媒体库条目带的
# streamdetails 只对入了库的条目有，Emby / 115 这类来源是空的 —— 那排规格徽标因此
# 常年没数据；信息标签不分来源，播什么读什么。
# 2026-12-09 在 CoreELEC 盒子（CoreELEC 21.3）实测：视频给 VideoPlayer.*，音乐给 MusicPlayer.*
# （位深只有 MusicPlayer.BitsPerSample 有，PCM 的位深才拿得到）；视频那几项在放音乐时
# 留着上一次的旧值（HDR 一直是 SDR），所以音乐的标签单独一组、只对音频播放器问。
MEDIA_LABELS_VIDEO = (
    "VideoPlayer.VideoResolution", "VideoPlayer.VideoCodec", "VideoPlayer.AudioCodec",
    "VideoPlayer.AudioChannels",
    "Player.Process(video.hdr.type)", "Player.Process(video.source.hdr.type)",
    "Player.Process(video.dovi.profile)",
    "Player.Process(video.dovi.bl.signal.compatibility)",
    "Window(10000).Property(hades.video.hdr10plus)",
    "Player.Process(videowidth)", "Player.Process(videoheight)",
)
MEDIA_LABELS_AUDIO = (
    "MusicPlayer.Codec", "MusicPlayer.BitRate",
    "MusicPlayer.Channels", "MusicPlayer.BitsPerSample", "MusicPlayer.Samplerate",
)


def read_labels(labels):
    """读一组信息标签 → {标签: 值}。Kodi 不认的标签会把标签名原样回回来，那种按空处理。"""
    try:
        got = kodi_call("XBMC.GetInfoLabels", {"labels": list(labels)}) or {}
    except Exception:                                  # noqa: BLE001  读不到就是没有
        return {}
    out = {}
    for key in labels:
        val = got.get(key)
        if val is None or str(val).strip().lower() == key.lower():
            continue
        out[key] = str(val).strip()
    return out


def _label_int(raw):
    """标签里的整数：千位分隔（"3,840"）、带单位（"3525 kb/s"）都认；不是数返回 0。"""
    try:
        return int(str(raw).replace(",", "").split()[0])
    except (TypeError, ValueError, IndexError):
        return 0


def _samplerate_khz(raw):
    """采样率 → kHz（"48" / "48000" / "44.1" 都认）；读不到返回 0。"""
    try:
        v = float(str(raw).replace(",", "").split()[0])
    except (TypeError, ValueError, IndexError):
        return 0.0
    if not 0 < v < 2000000:                     # Hz 上限 2MHz，防呆
        return 0.0
    return v if v <= 1000 else round(v / 1000.0, 1)


def _codec_short(raw, table):
    codec = str(raw or "").strip().lower()
    if codec.startswith("pcm"):
        return "PCM"
    return table.get(codec, codec.upper())


def _channel_label(n):
    return CHANNEL_LABEL.get(n, "%d.0" % n) if n > 0 else ""


def res_from_size(w, h):
    """像素宽高 → 分辨率档。宽银幕会把有效高度裁掉，所以宽高任一达标即认定为该档。"""
    if w >= 7600 or h >= 4300:
        return "8K"
    if w >= 3400 or h >= 1900:
        return "4K"
    if w >= 1700 or h >= 950:
        return "1080P"
    if w >= 1260 or h >= 700:
        return "720P"
    if w or h:
        return "576P" if (h >= 540 or w >= 960) else "480P"
    return ""


def _library_hdr(item):
    """媒体库条目里记的片源 HDR（只认正面结论）。老版本 Kodi 的媒体库根本没有 HDR 类型
    这一项，stream_specs 会把这类条目一律当 SDR —— 那不是读出来的，不能拿来当依据。"""
    hdr = stream_specs(item)[1]
    return "" if hdr in ("", "SDR") else {"杜比视界": "DV"}.get(hdr, hdr)


def _res_short(labels, item):
    raw = (labels.get("VideoPlayer.VideoResolution") or "").strip().lower()
    if raw in RES_SHORT:
        return RES_SHORT[raw]
    w, h = _label_int(labels.get("Player.Process(videowidth)")), \
        _label_int(labels.get("Player.Process(videoheight)"))
    if not (w and h):
        res, _hdr, _ch = stream_specs(item)
        return res if res in ("4K", "1080P") else ""
    return res_from_size(w, h)


def _hdr_short(labels, fallback):
    """片源 HDR 的短标签：DV / HDR10+ / HDR10 / Vivid / HLG / SDR。"""
    raw = (labels.get("Player.Process(video.hdr.type)")
           or labels.get("Player.Process(video.source.hdr.type)") or "").lower()
    if "dolby" in raw or "dovi" in raw or _label_int(labels.get("Player.Process(video.dovi.profile)")):
        return "DV"                     # 8.1 这类兼容层片源，类型报的是 HDR10、配置文件才是 8
    if "hdr10+" in raw or "hdr10plus" in raw or "hdr10 plus" in raw \
            or (labels.get("Window(10000).Property(hades.video.hdr10plus)") or "").lower() == "yes":
        return "HDR10+"
    if "vivid" in raw:
        return "Vivid"
    if "hdr10" in raw:
        return "HDR10"
    if "hlg" in raw:
        return "HLG"
    if "sdr" in raw:
        return "SDR"
    return fallback


def _dv_profile_short(labels):
    """杜比视界 profile 短标签：归一成 P7.6 / P8.1 / P5（2026-12-13 补全口径）。

    背景：Kodi 的 Player.Process(video.dovi.profile) 在 CoreELEC 上常只给主号 "7"/"8"/"5"，
    真正的完整号是「主号 + 基础层兼容性」——如 P7.6 = profile 7 + bl.signal.compatibility 6
    （README 已实测确认，不是 level）。所以主号为整数时，优先读兼容性标签拼出次版本；
    读不到兼容性就按主号补常见次版本（7→.6、8→.1、5→无）。标签本身带小数（7.6/8.1）
    则原样保留。读不到或非 DV 返回空串（前端自动省略，不显示孤立的 P）。
    """
    # 基础层兼容性 → 次版本后缀；1/.1、2/.2、3/.3、6/.6（P7 常见）、8/.8
    compat_suffix = {1: ".1", 2: ".2", 3: ".3", 6: ".6", 8: ".8"}
    # 读不到兼容性时的主号默认次版本（DV 规范常见值）
    default_suffix = {7: ".6", 8: ".1"}
    raw = str(labels.get("Player.Process(video.dovi.profile)") or "").strip()
    if not raw:
        return ""
    m = re.search(r"(\d+(?:\.\d+)?)", raw)
    if not m:
        return ""
    val = m.group(1).rstrip(".")
    try:
        major = int(float(val))
    except (TypeError, ValueError):
        return ""
    # 主号有效 1–9；0 是 Kodi 对非 DV 的占位值，越界也不当 profile
    if not (1 <= major <= 9):
        return ""
    # 标签本身带小数（且不是 .0）→ 已是完整号，原样用
    if "." in val and not val.endswith(".0"):
        return "P" + val
    # 整数主号：优先用基础层兼容性拼次版本（仅 7/8 双层 profile 有兼容性概念）
    suffix = ""
    if major in (7, 8):
        cr = str(labels.get("Player.Process(video.dovi.bl.signal.compatibility)") or "").strip()
        cm = re.search(r"(\d+)", cr)
        if cm:
            try:
                suffix = compat_suffix.get(int(cm.group(1)), "")
            except (TypeError, ValueError):
                suffix = ""
        if not suffix:
            suffix = default_suffix.get(major, "")
    return "P%d%s" % (major, suffix)


# ---- 4.11：DSD（.dsf / .dff / .dsd）----
# Kodi 用 ffmpeg 把 DSD 解成 PCM 再送声卡，报上来的都是解码后的 PCM 口径：编码名是
# dsd_lsbf_planar 这类解码器内部名，采样率是 DSD 率的 1/8（DSD64 → 352.8kHz），位深是
# PCM 的 8bit。原样上屏既认不出是 DSD，采样率也差 8 倍。这里按 DSD 口径换算：
# 采样率 ×8 还原成 DSD 率，位深固定 1bit，编码按 DSD64 / DSD128 … 命名。
DSD_EXTS = (".dsf", ".dff", ".dsd", ".dsdiff")
DSD_NAMES = {64: "DSD64", 128: "DSD128", 256: "DSD256", 512: "DSD512", 1024: "DSD1024"}
DSD_FMT = {".dsf": "DSF", ".dff": "DFF", ".dsdiff": "DFF", ".dsd": "DSD"}


def dsd_ext(name):
    """文件名对应的小写 DSD 后缀（带点）；不是 DSD 文件返回 ""。"""
    base = str(name or "").split("?", 1)[0].lower()
    cut = base.rfind(".")
    if cut < 0:
        return ""
    ext = base[cut:]
    return ext if ext in DSD_EXTS else ""


def is_dsd_item(name, cur):
    """按文件名或当前音频流编码认 DSD（两者任一命中即算）。"""
    return bool(dsd_ext(name)
                or str((cur or {}).get("codec") or "").strip().lower().startswith("dsd"))


def dsd_info(cur, name):
    """DSD 的媒体信息：只取播放器当前音频流的实况值。

    小主机实测（Kodi 22，.dsf）：currentaudiostream = {codec: dsd_lsbf_planar,
    samplerate: 352800, channels: 2, bitrate: 5644800}。不用 MusicPlayer.* 标签 ——
    DSD 若落在视频播放器里，这些标签是上一首留下的旧值。
    .dsd 这种 Kodi 不认扩展名的，samplerate 报 0、标签也是空的（小主机实测），
    这时用「码率 ÷ 声道数」反推 DSD 率（DSD 每声道每采样 1bit）。"""
    cur = cur or {}
    ext = dsd_ext(name)
    ch = _label_int(cur.get("channels"))
    try:
        bps = float(cur.get("bitrate")) or 0                        # bit/s
    except (TypeError, ValueError):
        bps = 0
    kbps = int(round(bps / 1000.0)) if bps else 0                   # 5644800 → 5645
    pcm_khz = _samplerate_khz(cur.get("samplerate"))         # 解码后的 PCM 率
    if pcm_khz:
        dsd_khz = round(pcm_khz * 8, 1)                      # 还原成 DSD 率
    elif bps and ch:
        dsd_khz = round(bps / ch / 1000.0, 1)               # 5644800 ÷ 2 → 2822.4
    else:
        dsd_khz = 0
    try:
        mult = int(round(dsd_khz / 44.1)) if dsd_khz else 0  # 44.1k 家族：64/128/256/512
    except (TypeError, ValueError):
        mult = 0
    return {
        "acodec": DSD_NAMES.get(mult, "DSD"),
        "ach": _channel_label(ch),
        "abitrate": kbps or None,
        "bits": 1 if dsd_khz else None,                      # DSD 是 1bit 流
        "sr": dsd_khz or None,                               # DSD 率（kHz）
        "dsd": True,
        "fmt": DSD_FMT.get(ext, ""),                         # 容器：DSF / DFF / DSD
    }


def media_info(ptype, item=None, props=None, dsd=False):
    """播放卡副标题后面的媒体信息（4.7）。

    视频：分辨率 / 视频编码 / 片源 HDR / 当前音轨的编码与声道；
    音频：编码 / 码率（kbps）/ 位深 / 采样率（kHz）/ 声道；
    DSD（4.11）：编码按 DSD64 / DSD128 … 命名，采样率与位深按 DSD 口径，另带容器名。
    哪一项读不到就没有哪一项，不猜、不补 0。"""
    cur = (props or {}).get("currentaudiostream") or {}
    if dsd:
        # dsd 传 True 时用条目自带路径；传文件名（115 直链等 Kodi 只给 id 的场景）时用它
        name = dsd if isinstance(dsd, str) else \
            ((item or {}).get("file") or (item or {}).get("path") or "")
        return dsd_info(cur, name)
    if ptype == "audio":
        lb = read_labels(MEDIA_LABELS_AUDIO)
        kbps = _label_int(lb.get("MusicPlayer.BitRate"))
        try:
            if not kbps and cur.get("bitrate"):
                kbps = int(cur["bitrate"]) // 1000            # 播放器属性里是 bit/s
        except (TypeError, ValueError):
            kbps = 0
        bits = _label_int(lb.get("MusicPlayer.BitsPerSample"))
        if not bits:
            m = re.match(r"pcm_[suf](16|24|32)", str(cur.get("codec") or "").lower())
            bits = int(m.group(1)) if m else 0
        sr = _samplerate_khz(lb.get("MusicPlayer.Samplerate")) or \
            _samplerate_khz(cur.get("samplerate"))
        return {
            "acodec": _codec_short(lb.get("MusicPlayer.Codec") or cur.get("codec"), AUDIO_SHORT),
            "ach": _channel_label(_label_int(lb.get("MusicPlayer.Channels"))
                                  or _label_int(cur.get("channels"))),
            "abitrate": kbps or None,
            "bits": bits or None,
            "sr": sr or None,
        }
    lb = read_labels(MEDIA_LABELS_VIDEO)
    res = _res_short(lb, item)
    return {
        "res": res,
        # 没读出视频分辨率 = 这一路里没有视频（视频播放器里放音乐、或还没解出来）：
        # 这几项留着上一次的旧值，不能拿来显示
        "vcodec": _codec_short(lb.get("VideoPlayer.VideoCodec"), VIDEO_SHORT) if res else "",
        "hdr": _hdr_short(lb, _library_hdr(item)) if res else "",
        # 4.18：杜比 profile 短标签（P7.6 / P8.1 / P5）；前端仅在 hdr=DV 时拼到副标题
        "dv": _dv_profile_short(lb) if res else "",
        "acodec": _codec_short(lb.get("VideoPlayer.AudioCodec") or cur.get("codec"), AUDIO_SHORT),
        "ach": _channel_label(_label_int(lb.get("VideoPlayer.AudioChannels"))
                              or _label_int(cur.get("channels"))),
    }


def app_volume():
    """当前音量（0–100 的整数）；读不到返回 None。"""
    try:
        return max(0, min(100, int((kodi_call("Application.GetProperties", {
            "properties": ["volume"]}) or {}).get("volume"))))
    except Exception:                                  # noqa: BLE001
        return None


def set_volume(value):
    """把音量设到 0–100（播放卡的音量控件）；返回实际生效的值。"""
    try:
        want = int(float(str(value).strip().rstrip("%")))
    except (TypeError, ValueError):
        return {"ok": False, "error": "音量必须是 0–100 的整数"}
    want = max(0, min(100, want))
    try:
        kodi_call("Application.SetVolume", {"volume": want})
    except (KodiError, OSError) as exc:
        return {"ok": False, "error": str(exc) or "Kodi 没有响应"}
    got = app_volume()
    return {"ok": True, "action": "volume", "volume": want if got is None else got}


def _as_list(val):
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if x not in (None, "")]
    return [str(val)] if str(val).strip() else []


def movie_meta(item):
    """整理电影元数据，供面板下方的信息区展示。"""
    item = item or {}
    cast = []
    for c in (item.get("cast") or []):
        if isinstance(c, dict) and c.get("name"):
            cast.append(str(c["name"]))
    runtime = item.get("runtime")
    try:
        runtime = int(runtime) if runtime else 0
    except (TypeError, ValueError):
        runtime = 0
    return {
        "year": display_year(item),
        "genres": _as_list(item.get("genre"))[:3],
        "runtime_min": int(round(runtime / 60.0)) if runtime else 0,
        "mpaa": item.get("mpaa") or "",
        "country": _as_list(item.get("country"))[:2],
        "director": _as_list(item.get("director"))[:2],
        "cast": cast[:4],
        "tagline": (item.get("tagline") or "").strip(),
    }


# Player.GetItem 需要一并取的字段。1Hz 轮询每秒都要用，做成常量，
# 不必每次调用都新建一个 25 元素的列表。
_LIST_FIELDS = ("title", "showtitle", "season", "episode", "tvshowid", "year",
                "artist", "album", "thumbnail", "art", "file", "runtime", "rating",
                "votes", "userrating", "plot", "plotoutline", "tagline", "genre",
                "director", "cast", "mpaa", "studio", "country", "premiered",
                "playcount", "streamdetails")


def kodi_list_fields():
    """Player.GetItem 需要一并取的字段（常量，多线程只读共享）。"""
    return _LIST_FIELDS


# 回查媒体库时用的字段（Player.GetItem 拿不到时补齐）
DETAIL_FIELDS = ["title", "year", "rating", "votes", "plot", "plotoutline", "tagline",
                 "genre", "director", "cast", "mpaa", "studio", "country", "runtime",
                 "premiered", "streamdetails", "season", "episode", "showtitle"]


class KodiError(Exception):
    pass


def hms_seconds(t):
    """Kodi 的 time 结构（hours/minutes/seconds[/milliseconds]）→ 秒。"""
    if not isinstance(t, dict):
        return 0
    try:
        return int(t.get("hours", 0) or 0) * 3600 + \
               int(t.get("minutes", 0) or 0) * 60 + \
               int(t.get("seconds", 0) or 0)
    except (TypeError, ValueError):
        return 0


def bridge_base(now=None):
    """Kodi 进程里那份命令桥的基址（http://127.0.0.1:PORT），没找到返回空串。
    探到一次就记住（xiaoi._bridge 也是按同一顺序探同一个端口段）；找不到 5 秒内
    不再重复探 —— 采集进程常先于 Kodi 启动，Kodi 一起来就有了。"""
    now = time.monotonic() if now is None else now
    if _RPC["bridge"]:
        return "http://127.0.0.1:%d" % _RPC["bridge"]
    if now < _RPC["probed"] or now < _RPC["norpc"]:
        return ""
    _RPC["probed"] = now + 5.0
    for port in range(BRIDGE_PORT0, BRIDGE_PORT0 + BRIDGE_TRIES):
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/builtin/ping" % port,
                                        timeout=0.6) as r:
                obj = json.loads(r.read().decode("utf-8", "replace") or "{}")
        except (urllib.error.URLError, OSError, ValueError):
            continue
        if obj.get("ok"):
            _RPC["bridge"] = port
            return "http://127.0.0.1:%d" % port
    return ""


def _transport_down(exc):
    """这条传输是不是「根本没连上」—— 只有这种情况才换另一条重发。
    超时不算：请求已经送到 Kodi，只是它还没忙完；这时换一条重发，等于把同一条
    指令（Player.Open / Player.Stop …）执行两遍。"""
    if isinstance(exc, urllib.error.HTTPError):
        # 401 网页服务设了账号密码 / 404 机器上是旧版桥没有这条通道 … 请求被直接
        # 拒绝、没有被执行，换路是安全的；5xx 不算（方法可能已经跑了一半）
        return exc.code in (401, 403, 404, 405)
    return isinstance(exc, urllib.error.URLError) and \
        not isinstance(exc.reason, (socket.timeout, TimeoutError))


def _rpc_post(url, payload, timeout):
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


def kodi_call(method, params=None, timeout=KODI_TIMEOUT):
    """调用 Kodi JSON-RPC，返回 result。

    两条传输自动切换（见文件上方「Kodi 播放状态」一段）：先走上次走通的那条，
    连不上再换另一条。失败时抛出的异常类型与 4.4 相同 —— Kodi 回了 error 抛
    KodiError；两条都连不上 / 超时抛 OSError 族，调用方照旧兜底。"""
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params:
        payload["params"] = params
    now = time.monotonic()
    order = [("web", KODI_RPC)]
    base = bridge_base(now)
    if base:
        order.insert(0, ("bridge", base + "/jsonrpc"))
    if _RPC["pref"] == "web" or method in _RPC["deny"]:
        order.reverse()
    last = None
    for name, url in order:
        try:
            obj = _rpc_post(url, payload, timeout)
        except Exception as exc:                          # noqa: BLE001
            if isinstance(exc, (socket.timeout, TimeoutError)) or (
                    isinstance(exc, urllib.error.URLError)
                    and isinstance(exc.reason, (socket.timeout, TimeoutError))):
                # 4.10：超时仍不换路重发（4.5 的理由不变：请求可能已经送到，重发
                # 等于同一条指令执行两遍）；但桥这条腿超时多半是命令桥线程卡死，
                # 先把它凉 60 秒 —— 否则它卡死期间每条指令都白等一个超时。60 秒后
                # bridge_base 重新探测，Kodi 重启 / 换端口也能自愈。
                if name == "bridge":
                    _RPC.update(bridge=0, probed=now + 5.0, norpc=now + 60.0)
                    _RPC["pref"] = "web"
                raise
            if not _transport_down(exc):
                raise
            last = exc
            if name == "bridge":
                if isinstance(exc, urllib.error.HTTPError):
                    _RPC["norpc"] = now + 300.0           # 桥在，但没有这条通道
                else:
                    _RPC.update(bridge=0, probed=now + 5.0)   # 桥没了：Kodi 重启 / 换端口
                _RPC["pref"] = "web"
            else:
                _RPC["pref"] = "bridge"
            continue
        if "error" in obj:
            err = obj["error"] or {}
            if name == "bridge" and err.get("code") == JSONRPC_NO_PERMISSION and len(order) > 1:
                # 桥这条路对这个方法没有权限：请求是被直接拒绝的、没有被执行，换网页
                # 服务重发是安全的；以后这个方法先走网页服务，不再每次白撞一下
                _RPC["deny"].add(method)
                last = KodiError(str(err.get("message", "rpc error")))
                continue
            raise KodiError(str(err.get("message", "rpc error")))
        if method not in _RPC["deny"]:
            _RPC["pref"] = name
        return obj.get("result")
    if last is not None:
        raise last
    raise KodiError("Kodi 没有响应")


# 巨库守护进程（17654）：文件列表 / 直链 / 播放等接口
JUKU_API = os.environ.get("ELEC_JUKU_API", "http://127.0.0.1:17654").rstrip("/")


PAN_TOKEN = "pan115://"        # 队列里代表「115 条目」的占位地址，直链在点到时才现签


def pan_token(fid, name=""):
    """115 条目在队列/列表里的占位地址：只带 id 与文件名，不预先签直链。

    本地登录时一条直链要问一次 115，几十条目录预签会把起播拖成十几秒；
    所以队列里只放这个 token，真正播放时（点某一行 / 上一首下一首）才
    现签一条。它只在本进程内流转，不会交给 Kodi。
    """
    fid = str(fid or "").strip()
    if not fid:
        return ""
    return "%s%s/%s" % (PAN_TOKEN, fid, urllib.parse.quote(str(name or ""), safe=""))


def pan_token_parts(value):
    """pan115://<fid>/<name> → (fid, name)；不是 token 就返回 (\"\", \"\")。"""
    v = str(value or "").strip()
    if not v.startswith(PAN_TOKEN):
        return "", ""
    rest = v[len(PAN_TOKEN):]
    fid, _, name = rest.partition("/")
    return (urllib.parse.unquote(fid.strip()),
            urllib.parse.unquote(name.strip()))


PAN_PLAY = "plugin://service.elecmonitor/play"


def pan_play_path(fid, name="", local=""):
    """115 条目交给 Kodi 的播放地址：走本插件自己的播放路由。

    为什么不能直接给直链：Kodi 对裸 URL 没有条目元数据，标题只能取 URL 里的
    文件名；115 的在线播放地址是 ``.../m3u8/<pickcode>.m3u8``，设备端就显示成
    一串 pickcode（3.34 只修了手机副屏，电视上仍是 id —— 3.35 修）。

    路径里**不带直链**：同一个条目每次都是同一个地址，Kodi 的续播进度才不会
    因为直链参数变化而分裂；直链在播放那一刻由 plugin_entry.py 现签。

    ``local``（3.36）：115 被 CloudDrive 挂载成本地目录时，把挂载路径一起带上，
    插件就直接放本地文件，完全不碰 115 的下载 CDN —— 那条 CDN 对扫码凭证一律
    403，音频在 web 端一直播不出来就是这么来的。
    """
    fid = str(fid or "").strip()
    if not fid:
        return ""
    query = {"file_id": fid}
    nm = str(name or "").strip()
    if nm:
        query["name"] = nm
    loc = str(local or "").strip()
    if loc:
        query["path"] = loc
    return "%s?%s" % (PAN_PLAY, urllib.parse.urlencode(query))


def _play_query(value):
    v = str(value or "").strip()
    if not v.startswith(PAN_PLAY):
        return {}
    try:
        return urllib.parse.parse_qs(urllib.parse.urlparse(v).query)
    except (ValueError, TypeError):
        return {}


def pan_path_parts(value):
    """plugin://service.elecmonitor/play?… → (fid, name)；不是本路由则 ("", "")。"""
    query = _play_query(value)
    if not query:
        return "", ""
    return ((query.get("file_id") or [""])[0].strip(),
            (query.get("name") or [""])[0].strip())


def pan_path_local(value):
    """播放路由里带的本地挂载路径；没有（或不是本路由）返回 ""。"""
    return ((_play_query(value).get("path") or [""])[0] or "").strip()


# --------------------------------------------------------------------------
# 115 → 本地挂载路径
#
# 4.2（用户 2026-12-07「选路径自适应」）：CloudDrive 挂载点各台机器不保证一致，
# 挂载根不再写死 —— PAN_MOUNT_ROOT 只作第一候选（3.36–4.1 的老路径，也是
# 回归测试可打的桩），它不存在就按候选清单自动探测；命中进程内缓存长期有效，
# 探不到 10 分钟后再试。探不到就当这台机器没有挂载，一律退回 115 直链
# （行为与 3.35 一致）。
#
# 设备端「进 115 文件夹放音频」走挂载，所以音频从来不受 115 下载 CDN 的 403
# 影响；而 web 端直链放不出声的就是它。映射办法：/files 的回包自带 path
# （cid → 目录名链，见 pan115.path_of），把名字依次拼到挂载根下面即可。
# 拿不到 path、目录不存在、文件不存在都退回直链。
# --------------------------------------------------------------------------
PAN_MOUNT_ROOT = "/storage/videos/CloudDrive/115"      # 第一候选（旧写死值）

_pan_dir_local = {}            # cid -> 挂载目录（"": 这台机器没有挂载/此目录缺失）
_pan_file_local = {}           # file_id -> 挂载文件（列目录时顺手记）
_pan_local_lock = threading.Lock()

# 挂载根探测的候选形态：
#   一  <任意根>/<带cloud字样目录>/115…   （如 /storage/videos/CloudDrive/115）
#   二  CD 根下直接是网盘目录            （如 /CloudNAS/CloudDrive/115网盘、
#                                          /CloudDrive/115网盘 —— CD2 默认挂载名）
#   三  /proc/mounts 里的 fuse 挂载点下找 115 目录（Linux 上最可靠）
_PAN_ROOT_BASES = ("/storage/videos", "/storage", "/mnt", "/media", "/cloud",
                   "/srv", "/data", "/CloudNAS", "/CloudDrive", "/")
_PAN_CLOUD_HINTS = ("clouddrive", "cloudnas", "cloud drive")
_PAN_DISK_HINTS = ("115",)                     # 网盘目录名以 115 开头即认
_PAN_ROOT_NEG_TTL = 600.0                      # 探不到：10 分钟内不再扫
_pan_root_hit = {"root": "", "neg": 0.0}       # 命中长期有效；挂载消失自动重探


def _pan_disk_dir(mount):
    """CD 挂载点下找 115 目录（名字以 115 开头）；没有返回 ""。"""
    try:
        subs = os.listdir(mount)
    except OSError:
        return ""
    for s in sorted(subs):
        if str(s).strip().lower().startswith(_PAN_DISK_HINTS):
            cand = posixpath.join(mount, str(s))
            if os.path.isdir(cand):
                return cand
    return ""


def _pan_root_probe():
    """扫一遍候选挂载根（只 listdir/isdir，各至多一层）；找到返回完整根，否则 ""。"""
    if os.path.isdir(PAN_MOUNT_ROOT):
        return PAN_MOUNT_ROOT
    try:                                       # 三：内核挂载表里的 fuse/CD2 点
        with open("/proc/mounts") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) < 2:
                    continue
                mp = parts[1]
                fsty = parts[2] if len(parts) > 2 else ""
                if "clouddrive" in fsty.lower() or \
                        any(k in mp.lower() for k in _PAN_CLOUD_HINTS):
                    cand = _pan_disk_dir(mp)
                    if cand:
                        return cand
    except OSError:
        pass
    for base in _PAN_ROOT_BASES:
        bl = base.strip("/").lower()
        cloudish = any(k in bl for k in _PAN_CLOUD_HINTS)
        if cloudish:                           # 二：挂载点本身就是 CD 根
            cand = _pan_disk_dir(base)
            if cand:
                return cand
        try:
            entries = os.listdir(base)
        except OSError:
            continue
        for e in sorted(entries):
            el = str(e).strip().lower()
            p = posixpath.join(base, str(e))
            if el.startswith(_PAN_DISK_HINTS):
                if cloudish and os.path.isdir(p):    # 二的展开形态
                    return p
            elif any(k in el for k in _PAN_CLOUD_HINTS):
                cand = _pan_disk_dir(p)              # 一/三
                if cand:
                    return cand
    return ""


def pan_mount_root():
    """当前机器的 115 挂载根；探不到返回 ""（4.2 自适应，见上方注释）。"""
    if os.path.isdir(PAN_MOUNT_ROOT):
        return PAN_MOUNT_ROOT          # 第一候选永远即时判断（也是回归测试的桩）
    with _pan_local_lock:
        r = _pan_root_hit["root"]
        if r:
            if os.path.isdir(r):
                return r
            _pan_root_hit["root"] = ""            # 挂载没了（重启/换盘）：重探
        if time.time() < _pan_root_hit["neg"]:
            return ""
    r = _pan_root_probe()
    with _pan_local_lock:
        _pan_root_hit["root"] = r
        if not r:
            _pan_root_hit["neg"] = time.time() + _PAN_ROOT_NEG_TTL
    return r


def pan_mount_dir(cid, fetch=False):
    """115 目录 cid → 本地挂载目录；没有挂载返回 ""。

    ``fetch=False`` 只查缓存（浏览目录时 /files 回包已经把 path 记下了）；
    ``fetch=True`` 允许在不知道时补一次极轻的列目录请求 —— 只在「起播一个
    没缓存过 cid 的目录」时用，避免为了播一首歌多发请求。
    """
    key = str(cid or "0").strip() or "0"
    with _pan_local_lock:
        if key in _pan_dir_local:
            return _pan_dir_local[key]
    names = None
    if pan115 is not None:
        try:
            names = pan115.path_of(key, fetch=fetch)
        except Exception:                       # 网络/解析异常：当作拿不到
            names = None
    if names is None:
        return ""                               # 不缓存：下次再试
    target = pan_mount_root()                   # 4.2：自适应探测的挂载根
    if target:
        for nm in names:
            nm = str(nm or "").strip()
            if not nm or "/" in nm or nm in (".", ".."):
                target = ""
                break
            target = posixpath.join(target, nm)
        if target and not os.path.isdir(target):
            target = ""
    with _pan_local_lock:
        _pan_dir_local[key] = target
        while len(_pan_dir_local) > 400:
            _pan_dir_local.pop(next(iter(_pan_dir_local)))
    return target


def pan_mount_file(cid, name, fetch=False):
    """cid + 文件名 → 本地挂载路径（只拼串，不做 stat；调用方自己判存在）。"""
    d = pan_mount_dir(cid, fetch=fetch)
    nm = str(name or "").strip()
    if not d or not nm or "/" in nm or nm in (".", ".."):
        return ""
    return posixpath.join(d, nm)


def pan_local_of(fid):
    return _pan_file_local.get(str(fid or "").strip(), "")


def _remember_local(fid, path):
    fid = str(fid or "").strip()
    if not fid or not path:
        return
    with _pan_local_lock:
        _pan_file_local[fid] = path
        while len(_pan_file_local) > 5000:
            _pan_file_local.pop(next(iter(_pan_file_local)))


def pan_item_ref(value):
    """115 条目的引用（内部 token 或播放路由）→ (fid, name)。"""
    fid, name = pan_token_parts(value)
    if fid:
        return fid, name
    return pan_path_parts(value)


def juku_file_id(url):
    """从 115 直链 / 占位地址里取 file_id。

    见过的写法：
      ...?d=vip-<UID>-<时间戳>-1-0               ← 115 的 d 参数
      ...?file_id=<file_id>
      https://115.com/api/video/m3u8/<file_id>.m3u8  ← 在线播放（3.34 加）
      pan115://<file_id>/<name>                      ← 本插件的队列占位（3.34 加）
    """
    if not url or "://" not in url:
        return ""
    tok, _ = pan_token_parts(url)
    if tok:
        return tok
    raw = str(url).split("|", 1)[0]          # 去掉 Kodi 的 |Cookie=… 头选项
    try:
        parsed = urllib.parse.urlparse(raw)
    except (ValueError, TypeError):
        return ""
    query = urllib.parse.parse_qs(parsed.query)
    fid = (query.get("file_id") or [""])[0].strip()
    if fid:
        return fid
    d = (query.get("d") or [""])[0].strip()
    if d:
        # vip-<uid>-<file_id>-<x>-<y>；file_id 是中间那段字母数字
        parts = d.split("-")
        for part in parts:
            if part and part.isalnum() and not part.isdigit() and part.lower() != "vip":
                return part
    # /files/video 给的 m3u8 就是拿 pickcode 当文件名，取它当 id
    base = posixpath.basename(parsed.path.rstrip("/"))
    stem = base[:-5] if base.lower().endswith(".m3u8") else ""
    if stem and stem.isalnum() and not stem.isdigit():
        return stem
    return ""


def juku_plugin_path(file_id, file_name):
    """走巨库插件自己的播放动作（等价于手机端「推送播放」）。

    不用队列里那条几十分钟前的旧直链，而是让插件现场重新解析一条新直链，
    UA 由插件按 Kodi 自己的值带上，大文件也不会 403。
    """
    query = urllib.parse.urlencode({
        "action": "play_user_pan",
        "provider": "CLOUD115",
        "file_id": file_id,
        "file_name": file_name or "",
        "vod_title": file_name or "",
    })
    return "plugin://plugin.video.juku/?" + query


_pan_cache = {}               # parent_id -> (ts, rows)
_pan_lock = threading.Lock()
_pan_net_calls = [0]          # 真正打到上游（115 / 巨库）的次数，缓存命中不计数
PAN_LIST_TTL = 20.0


def pan_is_local():
    """当前 115 后端是不是「本地登录」（没装巨库 / 不打算用巨库）。"""
    return bool(pan115 is not None and pan115.backend() == "local")


def _pan_norm(rows):
    """把两后端的条目统一成 {'id','name','folder','size','label'}。"""
    out = []
    for f in (rows or []):
        out.append({"id": (f.get("file_id") or "").strip(),
                    "name": (f.get("file_name") or "").strip(),
                    "folder": bool(f.get("is_folder")),
                    "size": f.get("size") or 0,
                    "label": f.get("size_label") or ""})
    return out


def _pan_items_from_local(parent_id):
    if pan115 is None:
        raise RuntimeError("115 网盘模块未加载")
    try:
        rows = pan115.list_all(parent_id, cap=1500)
    except pan115.PanError as exc:
        raise RuntimeError(str(exc))
    return _pan_norm(rows)


def _pan_items_from_juku(parent_id):
    if pan115 is not None:
        try:
            raw_rows = pan115.juku_files(parent_id)
        except pan115.PanError as exc:
            raise RuntimeError(str(exc))
        return _pan_norm(raw_rows)
    q = urllib.parse.urlencode({"provider": "CLOUD115", "parent_file_id": parent_id})
    url = JUKU_API + "/api/user_files?" + q
    with urllib.request.urlopen(url, timeout=15) as resp:
        raw_rows = json.loads(resp.read().decode("utf-8", "replace")).get("files") or []
    return _pan_norm(raw_rows)


def _pan_rows_uncached(parent_id=""):
    """列出一个目录的原始条目，两后端统一成同一套字段。

    {'id','name','folder','size','label'}；不过滤媒体、不分页。

    巨库在后端时，它会把「115 限流 405」也报成「凭证无效，请重新扫码登录」——
    照它的话说就是让用户白白重新登录一次。插件自己手里有凭证时，遇到这种失败
    就直连 115 复核一次：通了就用（巨库报错了），不通就把两边原话一起交上去，
    上层才判得出「这是限流，不是掉登录」。
    """
    if pan_is_local():
        return _pan_items_from_local(parent_id)
    try:
        return _pan_items_from_juku(parent_id)
    except RuntimeError as exc:
        if pan115 is None or not pan115.has_session():
            raise
        try:
            return _pan_items_from_local(parent_id)
        except RuntimeError as exc2:
            raise RuntimeError("%s；本地直连复核：%s" % (exc, exc2))


def pan_list_raw(parent_id="", ttl=None):
    """带短缓存的原始列表。

    浏览用（搜索已经改走 115 服务端，不再逐目录读）：进目录、返回上一级、点重进
    这些动作常把同一层反复读到，20 秒缓存能省掉一大半请求，也不会让用户看到过期内容。
    """
    parent_id = (parent_id or "").strip()
    now = time.time()
    ttl = PAN_LIST_TTL if ttl is None else ttl
    with _pan_lock:
        hit = _pan_cache.get(parent_id)
        if hit and now - hit[0] < ttl:
            return list(hit[1])
    rows = _pan_rows_uncached(parent_id)
    _pan_net_calls[0] += 1
    with _pan_lock:
        _pan_cache[parent_id] = (now, rows)
        while len(_pan_cache) > 40:
            _pan_cache.pop(next(iter(_pan_cache)))
    return list(rows)


def _pan_list_error(msg):
    """列目录失败时说人话：别把「等一会」或者「方法不对」说成登录失效。"""
    low = (msg or "").lower()
    if "method not allowed" in low or "方法不被接受" in msg:
        return "115 拒绝了列目录请求（请求方式不被接受）：%s" % (msg[:60],)
    if "429" in low or "限流" in msg or "too many" in low:
        return ("115 暂时拒绝了列目录请求（HTTP 429，短时限流）。"
                "这不是登录失效：等几分钟再进即可，搜索不受影响")
    if "405" in low:
        return ("115 暂时不响应列目录请求（405）。这多半是请求太密被短时封锁，"
                "不是登录失效：等几分钟再进即可，搜索不受影响")
    if "登录" in msg or "凭证" in msg or "990001" in msg:
        return "115 登录已失效：%s" % (msg[:60],)
    return msg


def pan_list(parent_id=""):
    """列出 115 网盘某个目录（只读）。

    巨库后端问守护进程的 /api/user_files；本地登录后端直接问 115 官方接口。
    两条路返回的条目字段一致，所以下游不用区分。
    页面里的「115 目录」用它逐级浏览；顺手把非媒体文件过滤掉，
    只留文件夹 + 视频/音频，避免 .nfo/.jpg/.zip 之类挤满列表。
    """
    parent_id = (parent_id or "").strip()
    out = []
    # 这一层在本地挂载里叫什么（没有挂载就是 ""）。算一次，给整层文件复用。
    dir_local = pan_mount_dir(parent_id) if pan_is_local() else ""
    for f in pan_list_raw(parent_id):
        name = f["name"]
        fid = f["id"]
        if not name or not fid:
            continue
        if f["folder"]:
            out.append({"id": fid, "name": name, "folder": True,
                        "size": 0, "label": ""})
            continue
        if not is_media_path(name):
            continue
        loc = ""
        if dir_local and "/" not in name:
            loc = posixpath.join(dir_local, name)
            _remember_local(fid, loc)
        out.append({"id": fid, "name": name, "folder": False,
                    "size": f["size"] or 0,
                    "label": f["label"] or "",
                    "audio": file_ext(name) in AUDIO_EXT,
                    "local": loc})
    out.sort(key=lambda x: (not x["folder"], natural_key(x["name"])))
    return {"ok": True, "parent": parent_id, "files": out, "total": len(out)}


# --------------------------------------------------------------------------
# 115 目录内搜索（严格限制在「当前文件夹及其所有子文件夹」）
#
# 交给 115 自己搜：/files/search 带 cid 就只在这个目录及其**所有子目录**里搜，
# 一次请求把整棵子树的命中给全（limit=1150 实测照给）。巨库的搜索走的也是这条
# 接口，它用了几年没出过事。
#
# 2.9 的旧实现是自己按目录 BFS（带 20 秒缓存、最多 150 个目录、8000 条），
# 一个几百子目录的分享目录就是几千次 /files 请求 —— 115 风控回 HTTP 405，而且
# 是**账号级**的：巨库那份会话一起被挡，页面直接显示成「掉登录」。所以这里不再
# 自己遍历，一次搜索 = 一到两次 HTTP，跟手动点几下没有区别。
#
# 仍然是异步任务：前端 POST 起 job、每 350ms 轮询，接口形状没变。
# --------------------------------------------------------------------------
PAN_SEARCH_MAX_HITS = 400         # 最多返回多少条命中（服务端一次能给 1150，够用）
PAN_SEARCH_JOB_TTL = 180.0        # job 存活时间（秒）

_pan_jobs = {}
_pan_job_seq = [0]
_pan_job_lock = threading.Lock()


def _pan_job_prune(now):
    with _pan_job_lock:
        dead = [k for k, v in _pan_jobs.items() if now - v["ts"] > PAN_SEARCH_JOB_TTL]
        for k in dead:
            _pan_jobs.pop(k, None)


def _pan_hit(f, cur):
    """把一条搜索结果转成页面要的行。

    f 是 pan115 那套字段（file_id / file_name / is_folder / size_label / parent），
    cur 是本次搜索的根目录 cid（结果里没带 parent 时兜底）。
    """
    name = f.get("file_name") or ""
    fid = f.get("file_id") or ""
    if not name or not fid:
        return None
    is_dir = bool(f.get("is_folder"))
    return {"id": fid, "name": name, "folder": is_dir,
            "size": 0 if is_dir else (f.get("size") or 0),
            "label": "" if is_dir else (f.get("size_label") or ""),
            "playable": is_dir or is_media_path(name),
            "audio": (not is_dir) and file_ext(name) in AUDIO_EXT,
            "parent": f.get("parent") or cur,
            "path": "", "crumbs": []}


def _pan_search_error(msg):
    """把上游错误翻成用户能照着做的一句话。"""
    low = msg.lower()
    if "405" in low or "429" in low or "限流" in msg or "too many" in low or "频繁" in msg:
        return ("115 暂时拒绝了这次搜索（限流，HTTP %s）。这不是登录失效："
                "等几分钟再搜一次即可，不用重新登录" % ("405" if "405" in low else "429"))
    if "登录" in msg or "凭证" in msg or "990001" in msg:
        return "115 登录已失效：%s。请重新登录后再搜" % (msg[:60],)
    return "搜索失败：%s" % (msg[:90],)


def _pan_search_run(job):
    """在当前目录子树里搜名字 —— 一次请求交给 115 自己搜。

    旧实现（2.9）是自己按目录 BFS：几百个子目录就是几千次 /files 请求，
    115 风控回 405，而且是账号级的，巨库那份会话一起废，页面显示成「掉登录」。
    现在走 /files/search 带 cid，服务端自己限定在「当前目录 + 所有子目录」，
    绝大多数情况一次请求就完事（limit=1150 一把给全）。
    """
    try:
        rows = []
        total = -1
        truncated = False
        if pan115 is None:
            raise RuntimeError("115 网盘未接入")
        if pan115.has_session():
            rows, total, truncated = pan115.search_tree(job["q"], job["parent"])
            job["scope_mode"] = "tree"
        else:
            # 插件手里没有凭证时，只能借巨库的搜索 —— 它不认目录、只回整盘前 200 条，
            # 这种情况必须明说，不能让用户以为「当前目录里就这些」。
            rows = pan115.juku_search(job["q"])
            job["scope_mode"] = "global"
            job["warning"] = ("本次是全盘搜索：插件没有自己的 115 凭证，目录范围限定不了；"
                              "在弹窗里重新扫码登录后，搜索就只落在当前目录里")
        job["folders"] = 1
        for f in rows:
            if job["cancelled"]:
                break
            job["scanned"] += 1
            hit = _pan_hit(f, job["parent"])
            if not hit:
                continue
            if len(job["files"]) >= PAN_SEARCH_MAX_HITS:
                truncated = True
                break
            job["files"].append(hit)
        if truncated or (total >= 0 and job["scanned"] < total):
            job["truncated"] = True
    except Exception as exc:                       # noqa: BLE001
        msg = str(exc)
        job["errors"].append(msg)
        job["aborted"] = True
        job["error"] = _pan_search_error(msg)
    finally:
        job["done"] = True
        job["ts"] = time.time()


def pan_search_start(parent_id="", keyword="", scope=None, limit=None):
    """在当前目录子树里搜名字，返回 job 快照。"""
    kw = (keyword or "").strip()
    if not kw:
        raise RuntimeError("请输入搜索关键词")
    now = time.time()
    _pan_job_prune(now)
    # 同一次面板里的新搜索：旧的都作废，别让它们的线程继续白跑
    with _pan_job_lock:
        for v in _pan_jobs.values():
            v["cancelled"] = True
        _pan_job_seq[0] += 1
        job_id = "%d-%d" % (int(now * 1000) % 100000000, _pan_job_seq[0])
        job = {"id": job_id, "ts": now, "parent": (parent_id or "").strip() or "",
               "q": kw, "files": [], "folders": 0, "warning": "", "scope_mode": "",
               "scanned": 0, "done": False, "truncated": False, "cancelled": False,
               "aborted": False, "error": "", "errors": [],
               "scope": [{"id": str(x.get("id") or ""), "name": str(x.get("name") or "")}
                         for x in (scope or []) if isinstance(x, dict)]}
        _pan_jobs[job_id] = job
    threading.Thread(target=_pan_search_run, args=(job,), daemon=True).start()
    return pan_search_status(job_id)


def pan_search_status(job_id):
    with _pan_job_lock:
        job = _pan_jobs.get(job_id)
    if not job:
        return {"ok": False, "error": "搜索任务已过期，请重新搜索"}
    files = list(job["files"])
    out = {"ok": True, "job": job_id, "q": job["q"], "parent": job["parent"],
           "scope": job["scope"], "files": files, "done": bool(job["done"]),
           "truncated": bool(job["truncated"]), "aborted": bool(job.get("aborted")),
           "folders": job["folders"], "scanned": job["scanned"],
           "scope_mode": job.get("scope_mode") or ""}
    if job["error"]:
        out["error"] = job["error"]
    if job.get("warning"):
        out["warning"] = job["warning"]
    elif job["errors"] and job["done"] and not files:
        out["warning"] = "；".join(job["errors"][:2])
    return out


def kodi_all(method, params, key, page=200):
    """分页读取 Kodi 列表，直到取完整目录/队列，避免默认 limits 造成截断。"""
    items, start, total = [], 0, None
    while True:
        p = dict(params or {})
        p["limits"] = {"start": start, "end": start + page}
        res = kodi_call(method, p) or {}
        batch = res.get(key) or []
        items.extend(batch)
        lim = res.get("limits") or {}
        if isinstance(lim.get("total"), int):
            total = lim["total"]
        if not batch or len(items) >= (total if total is not None else len(items)):
            break
        if len(batch) < page and total is None:
            break
        start += len(batch)
    return items, total if total is not None else len(items)


def image_ctype(data):
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF":
        return "image/webp"
    if data[:5].lower().startswith(b"<svg") or b"<svg" in data[:200]:
        return "image/svg+xml"
    return "image/jpeg"



# --------------------------------------------------------------------------
# 缺海报时的候选方案：只负责「找」和「给你看」，不写任何文件
# 真正落地必须等用户点确认，走 /api/poster/apply
# --------------------------------------------------------------------------
POSTER_EXT = (".jpg", ".jpeg", ".png", ".webp")
OVERRIDE_DIR = os.path.join(DATA_DIR, "poster-cache")
OVERRIDE_INDEX = os.path.join(OVERRIDE_DIR, "index.json")
# 用户下载的海报按「文件夹」复用的索引：目录 -> {name, kind}。
# 只允许剧集借用，电影永远不参与（见 apply_offer / _folder_override_key）。
FOLDER_INDEX = os.path.join(OVERRIDE_DIR, "folders.json")

# 文件名里的「季集」标识：命中就按剧集处理，而不是电影。
#   第1季第2集 / 第01季第02集
#   S1季E2集 / S01季E02集
#   S1E1 / S01E01 （X 为一位或多位数字，允许前导零）
_EP_MARK_RE = re.compile(
    r"(?:"
    r"第\s*\d+\s*季\s*第\s*\d+\s*集"
    r"|(?<![0-9a-z])s\s*\d+\s*季\s*e\s*\d+\s*集"
    r"|(?<![0-9a-z])s\s*\d{1,4}\s*e\s*\d{1,4}(?!\d)"
    r")", re.IGNORECASE)

# 同一套规则，但把季/集号拆成捕获组（第1季第2集 / S1季E2集 / S01E01）。
# Kodi 对插件源与 115 直链常把 season/episode 报成 -1，副标题就会显示成
# “S-1E-1”；这时按文件名里的真实季集号补回来。
_EP_SE_RE = re.compile(
    r"第\s*(\d+)\s*季\s*第\s*(\d+)\s*集"
    r"|(?<![0-9a-z])s\s*(\d+)\s*季\s*e\s*(\d+)\s*集"
    r"|(?<![0-9a-z])s\s*(\d{1,4})\s*e\s*(\d{1,4})(?!\d)", re.IGNORECASE)


def looks_like_episode(path):
    """文件名（含插件 URL 的 file_name 参数）里是否带季集标识。"""
    name = source_basename(path)
    return bool(name and _EP_MARK_RE.search(name))


def ep_mark_season_episode(path):
    """从文件名里取 (季, 集) 号；取不到返回 (None, None)。"""
    name = source_basename(path)
    if not name:
        return (None, None)
    m = _EP_SE_RE.search(name)
    if not m:
        return (None, None)
    g = m.groups()
    for s, e in ((g[0], g[1]), (g[2], g[3]), (g[4], g[5])):
        if s is not None and e is not None:
            try:
                return (int(s), int(e))
            except (TypeError, ValueError):
                return (None, None)
    return (None, None)


# --------------------------------------------------------------------------
# 4.41（用户 2026-12-16）：片头 / 片尾手动标记（按剧 + 季生效）
#   - 4.40（用户 2026-12-17）：电视端标记弹窗自带常驻进度条与时间，弹窗打开时进度条不消失
#   - 标记保存在数据目录的 intro_marks.json；剧级 no_prompt 控制「不再提示」
#   - 季级 intro_end（片头结束秒）/ credits_lead（片尾：距本集结束剩余秒）两类标记
#   - 4.39（用户 2026-12-17）：片尾改为按「离本集结束的时间」判定（credits_lead），
#     各集时长不同也能对齐片尾；旧的绝对秒数 credits_start 不再使用（视为过期需重标）
#   - 从片头开始播且该季没标记过 → 播放界面提示是否标记片头
#   - 播到距结束 3 分钟内且没标记片尾 → 播放界面提示是否标记片尾
#   - 后续观看时自动跳过已标记的片头 / 片尾
# --------------------------------------------------------------------------
MARKER_PATH = os.path.join(DATA_DIR, "intro_marks.json")
MARKER_FROM_HEAD_MAX = 15      # 起播位置 ≤15 秒算「从头播放」
MARKER_CREDITS_LEAD = 180      # 距结束 3 分钟内弹片尾标记提示
MARKER_MIN_INTRO = 3           # 片头标记最少 3 秒（避免起播瞬间误点）
MARKER_CREDIT_GRACE = 5        # 新条目起播后 5 秒内不跳过片尾（避开 GoTo 瞬间残留的旧进度）
MARKER_AUTO_NEXT_DELAY = 2.0   # 4.39：首次标记片尾后 2 秒自动起播下一集
MARKER_INTRO_PROMPT_MAX = 900  # 起播 15 分钟后不再显示片头提示（本次播放）
MARK_SYNC_INTERVAL = 15.0      # 4.35：多盒标记定时兜底同步间隔（有改动时立即推）
MARKER_FIELDS = ("intro_end", "credits_lead")   # 4.39：季级可同步字段（旧 credits_start 已废弃）
_MARK_SYNC_EVENT = threading.Event()
_MARK_SYNC_THREAD = None

_SEASON_DIR_RE = re.compile(
    r"^(?:season\s*\d+|s\d{1,2}|specials?|第\s*\d+\s*季|特别篇|番外)$", re.I)


def markers_load():
    """读取片头片尾标记数据；文件不存在或损坏返回空结构。"""
    try:
        with open(MARKER_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("shows"), dict):
            return markers_normalize(data)
    except Exception:                             # noqa: BLE001
        pass
    return {"shows": {}}


def markers_save(data):
    """原子落盘片头片尾标记数据。"""
    try:
        os.makedirs(os.path.dirname(MARKER_PATH) or ".", exist_ok=True)
        tmp = MARKER_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, MARKER_PATH)
        return True
    except Exception as exc:                      # noqa: BLE001
        print("[warn] 保存片头片尾标记失败: %r" % (exc,), file=sys.stderr)
        return False


def _marker_clean_word(text):
    return re.sub(r"[\s.\-_·:：,，]+", "", str(text or "")).lower()


# --------------------------------------------------------------------------
# 4.35：多盒片头/片尾标记同步（复用 peers.json 设备清单）
#   - 剧身份统一用「归一化剧名」nm:xxx（不再用各盒子各自的 tvshowid），
#     这样 A 盒标记的剧在 B/C 盒能按同一把钥匙识别；旧 tv:* 记录按 name 迁移。
#   - 每季片头/片尾各自带时间戳，合并规则：谁新谁赢；时间戳相同取较大值；
#     剧级 no_prompt=true 只要任一台设过就保留 —— 合并满足交换/结合/幂等，
#     三台盒子怎么互相推最终都是同一份数据。
#   - 变动立即推给 peers 清单里的其它盒子；收到并合并出新数据继续转发一跳，
#     另有 15 秒定时兜底，晚开机的盒子也会自动补齐。
# --------------------------------------------------------------------------
def _marker_show_key(name):
    nm = _marker_clean_word(name)
    if nm:
        return "nm:" + nm
    name = str(name or "").strip()
    if name:
        return "nm:" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]
    return ""


def _marker_pos_int(v):
    if isinstance(v, bool):
        return 0
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 0
    return n if n > 0 else 0


def _marker_ts_key(field):
    if field == "intro_end":
        return "intro_updated"
    if field == "credits_lead":
        return "credits_lead_updated"
    return field + "_updated"


def _marker_rec_merge(dst, src):
    """把一条剧记录合并进 dst（季/字段按时间戳取新，同时间取较大值）。

    4.41 起支持「清除标记」：字段值 0 + 新时间戳即删除墓碑，合并时按时间戳
    覆盖旧值并继续向其它盒子传播，避免某台盒子又把旧标记合并回来。"""
    name = str(src.get("name") or "").strip()
    if name:
        old = str(dst.get("name") or "")
        if len(name) > len(old) or (len(name) == len(old) and name > old):
            dst["name"] = name
    if ("no_prompt" in src) or ("no_prompt_updated" in src):
        sval = bool(src.get("no_prompt"))
        sts = _marker_pos_int(src.get("no_prompt_updated"))
        dval = bool(dst.get("no_prompt"))
        dts = _marker_pos_int(dst.get("no_prompt_updated"))
        if sts:
            if sts > dts or (sts == dts and sval and not dval):
                dst["no_prompt"] = sval
                dst["no_prompt_updated"] = sts
        elif sval and not dval and not dts:
            # 旧数据没有时间戳：true 仍按老的「只要设过就保留」兼容，
            # 但本机有更新的 false 时间戳时不能被它翻回去。
            dst["no_prompt"] = True
    seasons = src.get("seasons")
    if not isinstance(seasons, dict):
        return
    dst_seasons = dst.setdefault("seasons", {})
    for sn, srec in seasons.items():
        if not isinstance(srec, dict):
            continue
        sn = str(sn)
        d = dst_seasons.setdefault(sn, {})
        for f in MARKER_FIELDS:
            if f not in srec:
                continue
            val = _marker_pos_int(srec.get(f))
            tk = _marker_ts_key(f)
            ts = _marker_pos_int(srec.get(tk)) or _marker_pos_int(srec.get("updated"))
            cur = _marker_pos_int(d.get(f))
            cts = _marker_pos_int(d.get(tk)) or _marker_pos_int(d.get("updated"))
            if not ts:
                # 很旧的记录没有字段时间戳：只补空位，不覆盖本地已有的值/清除墓碑
                if val and not cur and not cts:
                    d[f] = val
                continue
            if ts > cts or (ts == cts and val > cur):
                d[f] = val if val else 0
                d[tk] = ts
        for f in MARKER_FIELDS:
            tk = _marker_ts_key(f)
            if _marker_pos_int(d.get(f)) and not _marker_pos_int(d.get(tk)):
                legacy = _marker_pos_int(srec.get("updated")) or _marker_pos_int(d.get("updated"))
                if legacy:
                    d[tk] = legacy
        upd = max(_marker_pos_int(srec.get("updated")),
                  _marker_pos_int(srec.get("intro_updated")),
                  _marker_pos_int(srec.get("credits_lead_updated")),
                  _marker_pos_int(srec.get("no_prompt_updated")))
        if upd > _marker_pos_int(d.get("updated")):
            d["updated"] = upd


def markers_normalize(data):
    """规整旧数据 / 合并结果：旧 tv:* 键按剧名迁到 nm:*，补齐字段时间戳。"""
    out = {"shows": {}}
    if not isinstance(data, dict):
        return out
    shows = data.get("shows")
    if not isinstance(shows, dict):
        return out
    for raw_key, show in shows.items():
        if not isinstance(show, dict):
            continue
        key = str(raw_key or "").strip()
        name = str(show.get("name") or "").strip()
        if not key.startswith("nm:"):
            nk = _marker_show_key(name)
            if nk:
                key = nk
        if not key:
            continue
        dst = out["shows"].setdefault(key, {"name": "", "seasons": {}})
        src = dict(show)
        seasons = src.get("seasons")
        if isinstance(seasons, dict):
            fixed = {}
            for sn, srec in seasons.items():
                if not isinstance(srec, dict):
                    continue
                # 4.39：只保留 intro_end / credits_lead 两类字段及其时间戳；
                # 旧版 credits_start（绝对秒数）无法反推原集时长，直接丢弃，
                # 该季片尾等于回到未标记状态，下次播到片尾前会重新提示标记。
                r = {}
                legacy_ts = _marker_pos_int(srec.get("updated"))
                for f in MARKER_FIELDS:
                    tk = _marker_ts_key(f)
                    v = _marker_pos_int(srec.get(f))
                    ts = _marker_pos_int(srec.get(tk))
                    if v and not ts and legacy_ts:
                        ts = legacy_ts
                    if v or ts:
                        r[f] = v if v else 0
                        if ts:
                            r[tk] = ts
                upd = max(legacy_ts,
                          _marker_pos_int(r.get("intro_updated")),
                          _marker_pos_int(r.get("credits_lead_updated")))
                if upd:
                    r["updated"] = upd
                fixed[str(sn)] = r
            src["seasons"] = fixed
        _marker_rec_merge(dst, src)
    clean = {}
    for key in sorted(out["shows"].keys()):
        rec = out["shows"][key]
        seasons = {}
        for sn in sorted((rec.get("seasons") or {}).keys()):
            s = rec["seasons"][sn]
            # 4.41：清除后的季记录保留字段 0 + 更新时间戳（删除墓碑），
            # 才能通过 peers 同步覆盖其它盒子上的旧标记。
            keep = False
            for f in MARKER_FIELDS:
                if _marker_pos_int(s.get(f)) or _marker_pos_int(s.get(_marker_ts_key(f))):
                    keep = True
                    break
            if keep:
                seasons[sn] = s
        rec["seasons"] = seasons
        if (not seasons and not rec.get("no_prompt")
                and not _marker_pos_int(rec.get("no_prompt_updated"))):
            continue
        clean[key] = rec
    return {"shows": clean}


def markers_merge(a, b):
    """合并两份标记（交换/结合/幂等），用于 A/B/C 多盒最终一致。"""
    na = markers_normalize(a)
    nb = markers_normalize(b)
    out = {"shows": {}}
    for key in sorted(set(na["shows"].keys()) | set(nb["shows"].keys())):
        rec = {"name": "", "seasons": {}}
        _marker_rec_merge(rec, na["shows"].get(key) or {})
        _marker_rec_merge(rec, nb["shows"].get(key) or {})
        out["shows"][key] = rec
    return markers_normalize(out)


def markers_canonical(data):
    return json.dumps(markers_normalize(data), ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"))


# --------------------------------------------------------------------------
# 4.41：片头片尾标记管理（网页/APP 管理页与电视端设置窗共用）
#   - set：按秒写入片头结束/片尾开始；clear：写入 0 + 新时间戳（删除墓碑）
#   - no_prompt 用布尔值 + 时间戳双向同步，支持恢复提示
# --------------------------------------------------------------------------
def _marker_next_ts(old=0):
    return max(int(time.time()), _marker_pos_int(old) + 1)


def _marker_field_key(name):
    n = str(name or "").strip().lower()
    if n in ("intro", "intro_end", "片头"):
        return "intro_end"
    # 4.39：片尾存「距本集结束剩余秒数」；老页面传来的 credits_start 也当剩余秒处理
    if n in ("credits", "credits_lead", "credits_start", "片尾"):
        return "credits_lead"
    return ""


def _marker_apply_field(srec, field, value):
    tk = _marker_ts_key(field)
    old_ts = max(_marker_pos_int(srec.get(tk)),
                 _marker_pos_int(srec.get("updated")))
    ts = _marker_next_ts(old_ts)
    srec[field] = int(value) if int(value or 0) > 0 else 0
    srec[tk] = ts
    srec["updated"] = max(_marker_pos_int(srec.get("updated")), ts)
    return ts


def _marker_apply_prompt(show, value):
    ts = _marker_next_ts(_marker_pos_int(show.get("no_prompt_updated")))
    show["no_prompt"] = bool(value)
    show["no_prompt_updated"] = ts
    return ts


def marker_admin_edit(body):
    """网页/APP 管理页调用：修改/清除片头片尾、恢复提示；同步落盘并广播 peers。"""
    if not isinstance(body, dict):
        return {"ok": False, "error": "请求格式不正确"}
    action = str(body.get("action") or "").strip().lower()
    show_name = str(body.get("show_name") or "").strip()
    show_key = str(body.get("show_key") or "").strip()
    if not show_key and show_name:
        show_key = _marker_show_key(show_name)
    if action not in ("set", "clear", "set_prompt", "restore_prompt"):
        return {"ok": False, "error": "未知操作"}
    if not show_key or not show_key.startswith("nm:"):
        return {"ok": False, "error": "缺少剧集标识"}
    season_raw = body.get("season")
    try:
        season = str(int(season_raw))
    except (TypeError, ValueError):
        return {"ok": False, "error": "季号不正确"}
    if int(season) < 0:
        return {"ok": False, "error": "季号不正确"}
    field = _marker_field_key(body.get("field"))
    raw_field = str(body.get("field") or "").strip().lower()
    targets = []
    value = 0
    prompt_val = False
    if action == "set":
        if not field:
            return {"ok": False, "error": "缺少要修改的字段"}
        try:
            value = int(float(body.get("value")))
        except (TypeError, ValueError):
            return {"ok": False, "error": "秒数不正确"}
        if field == "intro_end" and value < MARKER_MIN_INTRO:
            return {"ok": False, "error": "片头结束至少 %d 秒" % MARKER_MIN_INTRO}
        if field == "credits_lead" and value <= 0:
            return {"ok": False, "error": "片尾剩余秒数必须大于 0 秒"}
        targets = [field]
    elif action == "clear":
        if field:
            targets = [field]
        elif raw_field in ("", "all", "both", "season", "本季"):
            targets = list(MARKER_FIELDS)
        else:
            return {"ok": False, "error": "缺少要清除的字段"}
    elif action in ("set_prompt", "restore_prompt"):
        prompt_val = False if action == "restore_prompt" else bool(body.get("value"))

    w = globals().get("WATCHER")
    lock = getattr(w, "_mk_lock", None) if w is not None else None
    if lock is not None:
        lock.acquire()
    try:
        cached = getattr(w, "_marker_data", None) if w is not None else None
        base = markers_normalize(cached if isinstance(cached, dict) else markers_load())
        shows = base.setdefault("shows", {})
        if action in ("set", "clear", "set_prompt", "restore_prompt"):
            show = shows.setdefault(show_key, {"name": show_name or "", "seasons": {}})
            if show_name:
                show["name"] = show_name
            show.setdefault("seasons", {})
            srec = show["seasons"].setdefault(season, {}) \
                if action in ("set", "clear") else None
            if action == "set":
                _marker_apply_field(srec, field, value)
            elif action == "clear":
                for f in targets:
                    _marker_apply_field(srec, f, 0)
            else:
                _marker_apply_prompt(show, prompt_val)
        if not markers_save(base):
            return {"ok": False, "error": "保存失败"}
        if w is not None:
            w._marker_data = base
            mk = getattr(w, "_mk_cur", None)
            if (isinstance(mk, dict) and mk.get("key") == show_key
                    and str(mk.get("season")) == season):
                if action == "set":
                    mk[field] = value if value > 0 else None
                    if field == "intro_end":
                        w._mk_intro_skipped = True
                    else:
                        w._mk_credits_skipped = True
                elif action == "clear":
                    for f in targets:
                        mk[f] = None
                        kind = "intro" if f == "intro_end" else "credits"
                        if hasattr(w, "_mk_dismissed"):
                            w._mk_dismissed.add(kind)
                        if f == "intro_end":
                            w._mk_intro_skipped = True
                        else:
                            w._mk_credits_skipped = True
                    mk["prompt"] = ""
                else:
                    mk["no_prompt"] = prompt_val
                    if hasattr(w, "_mk_dismissed"):
                        w._mk_dismissed.add("intro")
                        w._mk_dismissed.add("credits")
    finally:
        if lock is not None:
            lock.release()
    marks_sync_kick()
    return {"ok": True, "marks": markers_load()}


def marks_apply_remote(remote, watcher=None):
    """把别的盒子的标记合并进本机；有变化才原子落盘并刷新内存缓存。"""
    if not isinstance(remote, dict):
        return False
    w = watcher if watcher is not None else globals().get("WATCHER")
    lock = getattr(w, "_mk_lock", None) if w is not None else None
    if lock is not None:
        lock.acquire()
    try:
        if w is not None and getattr(w, "_marker_data", None) is not None:
            base = markers_normalize(w._marker_data)
        else:
            base = markers_load()
        merged = markers_merge(base, remote)
        if markers_canonical(merged) == markers_canonical(base):
            if w is not None and getattr(w, "_marker_data", None) is None:
                w._marker_data = merged
            return False
        if not markers_save(merged):
            return False
        if w is not None:
            w._marker_data = merged
        return True
    finally:
        if lock is not None:
            lock.release()


def marks_sync_kick():
    """本机标记有改动：叫醒同步线程立即推给 peers。"""
    _MARK_SYNC_EVENT.set()


def marks_broadcast_async(skip=None, data=None, wait=False, timeout=1.8):
    """把本机标记推给 peers 清单里除自己（和 skip）以外的盒子。"""
    payload = data if isinstance(data, dict) else markers_load()
    me = peers_self()
    my_key = _peer_key(me)
    threads = []
    for it in peers_load():
        key = _peer_key(it)
        if key == my_key:
            continue
        if skip is not None and key == tuple(skip):
            continue
        th = threading.Thread(target=_peer_push_marks_one,
                              args=(it["host"], it["port"], payload, timeout),
                              name="marks-push", daemon=True)
        th.start()
        threads.append(th)
    if wait:
        for th in threads:
            th.join(timeout=timeout + 1.0)
    return len(threads)


def _peer_push_marks_one(host, port, data=None, timeout=1.8):
    """推一份标记给某台盒子；对方回的合并结果再并回本机（双向补齐）。"""
    payload = data if isinstance(data, dict) else markers_load()
    try:
        body = json.dumps({"marks": payload, "from": peers_self()},
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            "http://%s:%d/api/marks" % (host, int(port)),
            data=body, headers={"Content-Type": "application/json"},
            method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
        j = json.loads(raw.decode("utf-8", "replace") or "{}")
    except Exception:                               # noqa: BLE001
        return False              # 对方没开机 / 旧版没有该接口：静默跳过
    changed = False
    if isinstance(j, dict) and isinstance(j.get("marks"), dict):
        changed = marks_apply_remote(j["marks"])
    if changed:
        skip = (str(host).strip().lower(), int(port or PEER_PORT_DEFAULT))
        marks_broadcast_async(skip=skip, data=markers_load())
    return changed


def marks_incoming(remote, sender=None):
    """POST /api/marks 的核心：合并远端；有变化就落盘并继续转发给别的盒子。"""
    changed = marks_apply_remote(remote)
    if changed:
        skip = None
        if isinstance(sender, dict):
            sn = _peer_norm(sender)
            if sn is not None:
                skip = _peer_key(sn)
        marks_broadcast_async(skip=skip)
    return changed, markers_load()


def marks_sync_loop(interval=None):
    gap = float(interval if interval is not None else MARK_SYNC_INTERVAL)
    while True:
        try:
            marks_broadcast_async()
        except Exception as exc:                    # noqa: BLE001
            print("[warn] 片头片尾标记同步失败: %r" % (exc,), file=sys.stderr)
        _MARK_SYNC_EVENT.wait(max(1.0, gap))
        _MARK_SYNC_EVENT.clear()
        time.sleep(0.1)


def start_marks_sync(interval=None):
    """启动常驻同步线程（bootstrap 里调用一次；重复调用幂等）。"""
    global _MARK_SYNC_THREAD
    if _MARK_SYNC_THREAD is not None and _MARK_SYNC_THREAD.is_alive():
        return _MARK_SYNC_THREAD
    t = threading.Thread(target=marks_sync_loop, args=(interval,),
                         name="marks-sync", daemon=True)
    _MARK_SYNC_THREAD = t
    t.start()
    return t


def marker_identity(item, itype, src_name):
    """当前条目若是剧集且能认出季号 → (show_key, show_name, season, ep)。

    媒体库剧集优先用 tvshowid 做剧的身份；CD2/文件夹/115 这类没有媒体库
    信息的条目退化为「剧名归一化」做 key。季号优先用 Kodi 给的 season，
    报 -1/0 时按文件名里的 SxxExx / 第x季第x集 解析。"""
    if itype != "episode":
        return None
    item = item or {}
    season = field_int(item.get("season")) or 0
    ep = field_int(item.get("episode")) or 0
    ns, ne = ep_mark_season_episode(src_name)
    if season <= 0 and ns:
        season = ns
    if ep <= 0 and ne:
        ep = ne
    if season <= 0:
        return None
    raw_file = source_basename(src_name)
    stem = raw_file.rsplit(".", 1)[0] if raw_file else ""
    m = _EP_SE_RE.search(stem)
    prefix = stem[:m.start()].strip(" ._-·") if (m and m.start() > 0) else ""
    st = str(item.get("showtitle") or "").strip()
    name = ""
    if st and st not in (raw_file, stem) and not _EP_MARK_RE.search(st) \
            and not re.match(r"^s\d+e\d+$", st, re.I):
        name = st
    if not name and prefix:
        name = re.sub(r"[._]+", " ", prefix).strip()
    if not name:
        path = norm_path(src_name)
        if path and "://" not in path:
            d = posixpath.dirname(path.rstrip("/"))
            base = posixpath.basename(d)
            if base and _SEASON_DIR_RE.match(base):
                name = posixpath.basename(posixpath.dirname(d.rstrip("/")))
            elif base:
                name = base
    if not name:
        name = re.sub(r"[._]+", " ", prefix or stem or st or "").strip() or "未知剧集"
    # 4.35：所有盒子统一用「归一化剧名」当钥匙（不再用各盒子各自的 tvshowid），
    # 这样 A 盒标记后同步给 B/C，B/C 播放同一部剧时才能命中同一季标记。
    key = _marker_show_key(name)
    if not key:
        key = "nm:" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:12]
    return key, name, int(season), int(ep or 0)


def marker_intro_seconds(item, itype, src_name, data=None):
    """取该条目的已标记片头结束秒数；无标记/非剧集返回 0。"""
    ident = marker_identity(item, itype, src_name)
    if not ident:
        return 0
    if data is None:
        data = markers_load()
    show = (data.get("shows") or {}).get(ident[0]) or {}
    seas = (show.get("seasons") or {}).get(str(ident[2])) or {}
    try:
        return max(0, int(seas.get("intro_end") or 0))
    except (TypeError, ValueError):
        return 0


def marker_open_item(path, title="", season=None, episode=None, showtitle=""):
    """把待播放的路径/标题整理成 marker_identity 认得的剧集条目。"""
    src = path or title or ""
    ns, ne = ep_mark_season_episode(src)
    if not (ns and ne) and title:
        ns, ne = ep_mark_season_episode(title)
    try:
        season = int(season) if season not in (None, "") else 0
    except (TypeError, ValueError):
        season = 0
    try:
        episode = int(episode) if episode not in (None, "") else 0
    except (TypeError, ValueError):
        episode = 0
    if season <= 0 and ns:
        season = int(ns)
    if episode <= 0 and ne:
        episode = int(ne)
    if season <= 0 or episode <= 0:
        return None
    return {"file": path or "", "title": title or "",
            "showtitle": showtitle or "", "season": season, "episode": episode}


def marker_intro_for_open(path, title="", season=None, episode=None,
                          showtitle="", media="video"):
    """起播前查片头标记：Player.Open 可直接带 resume 时间，真正无感跳过。"""
    if media and media != "video":
        return 0
    item = marker_open_item(path, title, season, episode, showtitle)
    if not item:
        return 0
    return marker_intro_seconds(item, "episode", path or title or "")


def marker_resume_value(sec):
    """Kodi Player.Open options.resume 的 Time 结构。"""
    sec = max(0, int(sec or 0))
    return {"resume": {"hours": sec // 3600,
                       "minutes": (sec % 3600) // 60,
                       "seconds": sec % 60, "milliseconds": 0}}


def poster_folder(file_path):
    """海报复用的「文件夹」标识：只认真实目录。

    插件 URL（plugin://…）、115 直链都没有文件夹概念 —— 那边返回空串，
    宁可让海报只作用于当前这一集，也不跨剧串用。
    """
    raw = norm_path(file_path)
    if not raw or "://" in raw:
        return ""
    d = posixpath.dirname(raw.rstrip("/"))
    return d if d and d != raw else ""


def image_size(data):
    """尽量从字节里读出图片尺寸，读不出返回 (0, 0)。"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            return (int.from_bytes(data[16:20], "big"),
                    int.from_bytes(data[20:24], "big"))
        if data[:2] == b"\xff\xd8":
            i, n = 2, len(data)
            while i + 9 < n:
                if data[i] != 0xFF:
                    i += 1
                    continue
                m = data[i + 1]
                if m in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                         0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    return (int.from_bytes(data[i + 7:i + 9], "big"),
                            int.from_bytes(data[i + 5:i + 7], "big"))
                if m in (0xD8, 0xD9) or 0xD0 <= m <= 0xD7:
                    i += 2
                    continue
                i += 2 + int.from_bytes(data[i + 2:i + 4], "big")
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
            if data[12:16] == b"VP8X":
                return (1 + int.from_bytes(data[24:27], "little"),
                        1 + int.from_bytes(data[27:30], "little"))
    except Exception:
        pass
    return (0, 0)


def aspect_note(w, h):
    """给用户看的适配说明：这个比例放到 2:3 的海报框里会怎样。"""
    if not w or not h:
        return u"尺寸未知，按原图比例显示"
    r = w / float(h)
    if r <= 0.72:
        return u"%d×%d · 竖版，接近 2:3，铺满不裁切" % (w, h)
    if r <= 0.86:
        return u"%d×%d · 接近方形，左右会留少量底" % (w, h)
    if r <= 1.05:
        return u"%d×%d · 方形图，上下留边" % (w, h)
    return u"%d×%d · 横版图，按框裁切后主体可能被切" % (w, h)


def local_poster_candidates(media_file, kind, season=None):
    """同目录 / 上一级目录里常见的海报文件（只列真实存在的）。"""
    out = []
    if not media_file or not os.path.isabs(media_file):
        return out
    d = os.path.dirname(media_file)
    base = os.path.splitext(os.path.basename(media_file))[0]
    names = []
    if kind == "episode" and season:
        try:
            names.append("season%02d-poster" % int(season))
        except (TypeError, ValueError):
            pass
    names += ["%s-poster" % base, base, "poster", "folder", "cover", "front"]
    dirs = [d]
    parent = os.path.dirname(d)
    if kind == "episode" and parent and parent != d:
        dirs.append(parent)          # 剧集常见于 Show/Season 01/ 结构
    seen = set()
    for dd in dirs:
        for n in names:
            for ext in POSTER_EXT:
                p = os.path.join(dd, n + ext)
                rp = os.path.realpath(p)
                if rp in seen or not os.path.isfile(p):
                    continue
                seen.add(rp)
                out.append(p)
    return out


POSTER_MAX_CANDS = 8       # 一次最多给几张候选（带编号让人挑）
POSTER_MIN_EDGE = 240      # 短边小于这个像素的图不要，放大更糊
POSTER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _http_get(url, timeout=10, limit=8 * 1024 * 1024, referer=""):
    """抓一段字节；失败返回 None，绝不抛异常影响主循环。"""
    headers = {"User-Agent": POSTER_UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(limit)
    except Exception:
        return None


def _http_json(url, timeout=10):
    raw = _http_get(url, timeout=timeout, limit=1024 * 1024)
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return None


def is_image_bytes(data):
    if not data or len(data) < 2048:
        return False
    return (data[:3] == b"\xff\xd8\xff"
            or data[:8] == b"\x89PNG\r\n\x1a\n"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            or data[:6] in (b"GIF87a", b"GIF89a"))


def _as_text(v):
    """Kodi 的 artist / genre 等字段可能是列表，统一成字符串。"""
    if isinstance(v, (list, tuple)):
        return u"、".join([str(x) for x in v if x])
    return str(v or "")


def search_term(text):
    """把文件名/标题洗成能拿去搜的词：去扩展名、季集号、压制参数。"""
    s = os.path.splitext(os.path.basename(text or ""))[0]
    s = re.sub(r"(?i)\bS\d{1,2}\s*E\d{1,3}\b", " ", s)
    s = re.sub(r"(?i)\b(2160p|1080p|720p|480p|4k|uhd|web[-_.]?dl|webrip|bluray|bdrip|hdtv|"
               r"hdrip|x26[45]|h26[45]|hevc|avc|aac|ac3|eac3|dts|ddp|atmos|10bit|8bit|"
               r"hdr|dv|remux|proper|repack|extended|remastered)\b", " ", s)
    s = re.sub(r"[\[\]\(\)\{\}_\.\-]+", " ", s)
    return re.sub(r"\s{2,}", " ", s).strip()


def tvmaze_poster_plans(query, limit=6):
    """TVmaze：一部剧通常有十几张官方海报，挑竖版的几张。"""
    out = []
    if not query:
        return out
    hits = _http_json("https://api.tvmaze.com/search/shows?q=" + urllib.parse.quote(query)) or []
    for hit in hits[:2]:
        sh = hit.get("show") or {}
        sid = sh.get("id")
        if not sid:
            continue
        name = sh.get("name") or query
        year = (sh.get("premiered") or "")[:4]
        imgs = _http_json("https://api.tvmaze.com/shows/%s/images" % sid) or []
        for im in imgs:
            if im.get("type") != "poster":
                continue
            r = (im.get("resolutions") or {}).get("original") or {}
            u = r.get("url") or ""
            if not u:
                continue
            out.append({"source": u"TVmaze", "label": u"%s %s" % (name, year),
                        "file": u"TVmaze · %s" % name, "url": u,
                        "hw": (r.get("width"), r.get("height")),
                        "reason": u"TVmaze 收录的《%s》%s 官方海报" % (name, year or u"")})
            if len(out) >= limit:
                return out
    return out


def _itunes_up(u):
    """把 iTunes 的 100x150 缩略图换成 6 倍尺寸。"""
    m = re.search(r"/(\d+)x(\d+)bb", u or "")
    if not m:
        return u or ""
    return u.replace(m.group(0), "/%dx%dbb" % (int(m.group(1)) * 6, int(m.group(2)) * 6))


def itunes_poster_plans(itype, title, item, limit=4):
    """iTunes 商店：电影海报 / 剧集季封面 / 专辑封面，免密钥。"""
    out = []
    if itype == "movie":
        term, media, entity = search_term(title), "movie", "movie"
    elif itype == "episode":
        term, media, entity = search_term(item.get("showtitle") or title), "tvShow", "tvSeason"
    else:
        album = _as_text(item.get("album")).strip()
        artist = _as_text(item.get("artist")).strip()
        term = ("%s %s" % (artist, album)).strip() or search_term(title)
        media, entity = "music", "album"
    if not term:
        return out
    d = _http_json("https://itunes.apple.com/search?media=%s&entity=%s&limit=6&term=%s"
                   % (media, entity, urllib.parse.quote(term)), timeout=12) or {}
    for r in (d.get("results") or [])[:limit]:
        u = _itunes_up(r.get("artworkUrl100") or r.get("artworkUrl60") or "")
        if not u:
            continue
        nm = r.get("trackName") or r.get("collectionName") or r.get("artistName") or term
        out.append({"source": u"iTunes", "label": nm, "url": u,
                    "file": u"iTunes 商店 · %s" % nm,
                    "reason": u"iTunes 商店里《%s》的封面图" % nm})
    return out


def bing_poster_plans(query, limit=4):
    """必应图片（竖版过滤）：覆盖豆瓣/IMDb 等站点，缺图时的兜底来源。"""
    out = []
    if not query:
        return out
    q = urllib.parse.quote(query + u" 海报")
    raw = _http_get("https://cn.bing.com/images/search?q=%s&qft=+filterui:aspect-tall&form=IRFLTR" % q,
                    timeout=12, limit=3 * 1024 * 1024)
    if not raw:
        raw = _http_get("https://cn.bing.com/images/search?q=%s" % q, timeout=12, limit=3 * 1024 * 1024)
    if not raw:
        return out
    txt = raw.decode("utf-8", "replace")
    urls = []
    for m in re.finditer(r'murl(?:&quot;|")\s*:\s*(?:&quot;|")(.+?)(?:&quot;|")', txt):
        u = m.group(1).replace("\\/", "/").replace("&amp;", "&")
        if u.startswith("http") and u not in urls:
            urls.append(u)
    for u in urls[:limit]:
        host = urllib.parse.urlsplit(u).netloc
        out.append({"source": u"必应图片", "label": host, "url": u,
                    "file": u"必应图片 · %s" % host,
                    "reason": u"必应图片搜到的竖版图，来源站点 %s" % host, "referer": "https://cn.bing.com/"})
    return out


def coverart_poster_plans(term, limit=3):
    """MusicBrainz + Cover Art Archive：音频专辑封面，免密钥。"""
    out = []
    if not term:
        return out
    d = _http_json("https://musicbrainz.org/ws/2/release/?fmt=json&limit=3&query="
                   + urllib.parse.quote(term), timeout=8) or {}
    for rel in ((d.get("releases") or []))[:limit]:
        rid = rel.get("id")
        if not rid:
            continue
        nm = rel.get("title") or term
        out.append({"source": u"Cover Art Archive",
                    "label": nm, "url": "https://coverartarchive.org/release/%s/front-500" % rid,
                    "file": u"Cover Art Archive · %s" % nm,
                    "reason": u"MusicBrainz / Cover Art Archive 收录的《%s》专辑封面" % nm})
    return out


class PlayerWatcher(object):
    """按 1Hz 轮询 Kodi，维护当前播放状态与海报缓存。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = dict(PLAYER_IDLE)
        self.posters = {}        # key -> (bytes, ctype)
        self.poster_order = []   # 简易 LRU
        self._ep_cache = None    # ((qid, cur), ts, data) 待看列表缓存
        # 4.18：eps 签名缓存 —— 文件夹列表动辄 200 项 / 80KB，若每秒随 metrics
        # 全量下发，手机状态栏会看到 1.5MB/s 的突发峰值。这里按 eps 内容算一个
        # 签名，客户端带上次的签名来取，一致就只回空 eps（省 99% 流量），变了
        # 才回全量。签名覆盖 cur/watched/pos 等动态字段，切歌高亮变化会触发重发。
        self._eps_sig = ""       # 当前 eps 内容签名
        self._eps_cache = []     # 当前 eps 全量（未变时客户端从自己缓存取）
        self._detail_cache = {}  # (kind, id) -> (ts, details) 媒体库补全缓存
        self._dir_cache = {}     # (folder, file, qid, qsize) -> (ts, 文件夹列表)
        self._overrides = {}     # 用户确认过的海报：item 签名 -> 缓存文件名
        self._folders = {}       # 用户下载过的剧集海报：文件夹 -> {name, kind}
        self.proposal = None     # 当前候选方案（未确认，不落盘）
        self._prev_proposal = None  # 同一部片刚被换掉的上一批（页面可能还停在它上面）
        self._offer_args = None  # 最近一次找海报的参数，供「重新查找」同步重建
        self._offer_lock = threading.Lock()   # 探测线程与 HTTP 线程都可能重建批次
        self._last_sig = ""      # 最近一轮探测看到的条目签名
        self._deftrack_sig = ""  # 4.21：已选过默认轨的条目签名（换片才重选，防重复/防覆盖手动切轨）
        self._dt_lock = threading.Lock()  # 4.22：多入口(fast/轮询/事件桥)共用，保护 sig 检查→赋值原子性
        self._force_next = False # 没有参数可复用时的兜底：下一轮探测强制重找
        # 播放上下文：从哪个列表起播就记下整条列表，队列、上一首/下一首、
        # 右侧播放列表都以它为准（115/文件夹起播时 Kodi 队列原本只有一条）。
        self._ctx = None
        self._pl_lock = threading.Lock()
        self._pl_gen = 0
        # 115 本地登录：直链播放时 Kodi 只认 URL 里的文件名（m3u8 甚至是
        # pickcode.m3u8），片名会显示成一串 id。起播时把 id→真实文件名记下来，
        # 页面取标题时按 id 纠正。
        self._pan_names = {}
        # 设备端接管（3.43）：Kodi 界面直接播 115 挂载文件、不经本插件时的
        # 自动补队列。_dev_taken 记接管过的文件做去重；_last_open_ts 盖住
        # 本插件每一次下发起播指令的时间，接管在它面前让路。
        self._dev_taken = {}
        self._last_open_ts = 0.0
        self._load_offers()
        self._thread = threading.Thread(target=self._run, name="player")
        self._thread.daemon = True
        self._stop = False
        # 4.37：Emby 推送在播登记（只维护条目/上下文，进度由 Emby Next Gen 上报）
        self._emby_play = None      # {"id","psid","gen_sid","open"}
        # 4.41：片头/片尾标记提示与自动跳过（按剧+季，数据在 intro_marks.json）
        self._mk_lock = threading.RLock()
        self._marker_data = None    # 内存缓存的标记数据，首次用到时懒加载
        self._mk_cur = None         # 当前播放条目的标记快照（含 prompt）
        self._mk_sig = ""           # 当前播放签名（换集才重置提示状态）
        self._mk_from_head = False
        self._mk_dismissed = set()  # 本次播放已关闭的提示 kind
        self._mk_credits_shown = False
        self._mk_intro_skipped = False
        self._mk_credits_skipped = False
        self._mk_started_at = 0.0

    def start(self):
        self._load_overrides()
        self._load_folders()
        self._thread.start()
        # 4.22 无感切轨：Kodi 9090 在本机不推 Player 事件，主轮询 1s 才发现新片
        # 太慢。另起一个 0.2s 轻量线程专做默认轨检测，命中后即设（sig 去重，
        # 与主轮询/事件桥共用 _start_deftrack，谁先到谁设，不会重复）。
        threading.Thread(target=self._fast_deftrack_loop,
                         name="fast-deftrack", daemon=True).start()

    def _fast_deftrack_loop(self):
        """高频（0.2s）检测新片并设默认轨 —— 无感切轨主路径。

        只做最轻的三步：ActivePlayers → GetItem → _start_deftrack。
        _start_deftrack 靠 _deftrack_sig 保证每片只设一次，多入口安全。
        播放器空闲/音乐/Emby 流均由内部快速跳过，开销极小。"""
        while not self._stop:
            try:
                players = kodi_call("Player.GetActivePlayers") or []
                if players:
                    p = players[0]
                    ptype = p.get("type", "")
                    if ptype not in ("audio", "picture"):
                        pid = p.get("playerid", 0)
                        res = kodi_call("Player.GetItem", {
                            "playerid": pid,
                            "properties": ["title", "label", "file", "path",
                                           "type", "season", "episode"],
                        }) or {}
                        item = res.get("item", {}) or {}
                        self._start_deftrack(item, pid, tag="fast")
            except Exception:                 # noqa: BLE001
                pass
            time.sleep(0.2)

    @staticmethod
    def _eps_sign(eps):
        """按 eps 内容算签名：覆盖 se/title/cur/watched/pos/file 全部字段。
        切歌（cur 高亮移动）、标记已看（watched）都会让签名变化 -> 重发全量。"""
        if not eps:
            return ""
        h = hashlib.md5()
        for e in eps:
            if not isinstance(e, dict):
                continue
            h.update(json.dumps(e, sort_keys=True, ensure_ascii=False).encode("utf-8"))
            h.update(b"\x1f")
        return h.hexdigest()

    def snapshot(self, client_eps_sig=""):
        with self.lock:
            s = dict(self.state)
            eps = s.get("eps") or []
            sig = self._eps_sign(eps)
            # 内容变了（或客户端没带签名）：刷新全量缓存并下发
            if sig != self._eps_sig:
                self._eps_sig = sig
                self._eps_cache = list(eps)
            unchanged = bool(client_eps_sig) and client_eps_sig == sig
            if unchanged:
                # 客户端已持有相同列表：回空，前端从自己缓存恢复。
                # 只省 eps 这一项，其余 player 字段照常下发。
                s["eps"] = []
            s["eps_sig"] = sig
            s["eps_omitted"] = unchanged
            return s

    # ---------------- 海报 ----------------
    def _cache_get(self, key):
        with self.lock:
            item = self.posters.get(key)
            if item and key in self.poster_order:
                self.poster_order.remove(key)
                self.poster_order.append(key)
            return item

    def _cache_put(self, key, value):
        with self.lock:
            self.posters[key] = value
            if key in self.poster_order:
                self.poster_order.remove(key)
            self.poster_order.append(key)
            while len(self.poster_order) > POSTER_CACHE_MAX:
                old = self.poster_order.pop(0)
                self.posters.pop(old, None)

    def fetch_image(self, art_url):
        """把 Kodi 的 image:// URL 代理成真实图片字节，带缓存。"""
        if not art_url:
            return None
        key = hashlib.sha1(art_url.encode("utf-8")).hexdigest()[:16]
        hit = self._cache_get(key)
        if hit:
            return key, hit
        # 4.5：先走命令桥（Kodi 进程里 xbmcvfs 读，不依赖网页服务 8080），
        # 桥没有再走网页服务的 /image/。取图是只读的，哪条失败都可以放心换下一条。
        quoted = urllib.parse.quote(art_url, safe="")
        urls = [KODI_IMAGE + quoted]
        base = bridge_base()
        if base:
            urls.insert(0, base + "/image?src=" + quoted)
        if _RPC["pref"] == "web":
            urls.reverse()
        data = b""
        for url in urls:
            try:
                with urllib.request.urlopen(url, timeout=25) as resp:
                    data = resp.read()
                if data and len(data) >= 64:
                    break
            except Exception as exc:                      # noqa: BLE001
                print("[warn] 海报获取失败: %r" % (exc,), file=sys.stderr)
                data = b""
        if not data or len(data) < 64:
            return None
        val = (data, image_ctype(data))
        self._cache_put(key, val)
        return key, val

    # ---------------- 缺海报：候选（只读）与确认后落地 ----------------
    def _load_offers(self):
        self._overrides = {}

    def _load_overrides(self):
        try:
            with open(OVERRIDE_INDEX, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self._overrides = data
        except Exception:
            self._overrides = {}

    def _save_overrides(self):
        try:
            os.makedirs(OVERRIDE_DIR, exist_ok=True)
            tmp = OVERRIDE_INDEX + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._overrides, f, ensure_ascii=False, indent=1)
            os.replace(tmp, OVERRIDE_INDEX)
        except Exception as exc:
            print("[warn] 保存海报索引失败: %r" % (exc,), file=sys.stderr)

    def _load_folders(self):
        try:
            with open(FOLDER_INDEX, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._folders = data if isinstance(data, dict) else {}
        except Exception:
            self._folders = {}

    def _save_folders(self):
        try:
            os.makedirs(OVERRIDE_DIR, exist_ok=True)
            tmp = FOLDER_INDEX + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._folders, f, ensure_ascii=False, indent=1)
            os.replace(tmp, FOLDER_INDEX)
        except Exception as exc:
            print("[warn] 保存文件夹海报索引失败: %r" % (exc,), file=sys.stderr)

    def _folder_override_key(self, itype, folder):
        """同文件夹里下载过的剧集海报。

        只给「已判定为剧集」的条目用：电影、音乐、未识别类型一律返回空，
        保证电影永远不会拿到某部剧的海报。
        """
        if itype != "episode" or not folder:
            return ""
        ent = (self._folders or {}).get(folder) or {}
        if (ent.get("kind") or "") != "episode":
            return ""
        name = ent.get("name") or ""
        path = os.path.join(OVERRIDE_DIR, name)
        if not name or not os.path.isfile(path):
            return ""
        key = "fd" + hashlib.sha1(folder.encode("utf-8")).hexdigest()[:16]
        if self._cache_get(key):
            return key
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            return ""
        if len(data) < 64:
            return ""
        self._cache_put(key, (data, image_ctype(data)))
        return key

    def _art_poster_cand(self, item, itype):
        """Kodi 图库里该条目自己的海报地址（剧集只看剧集主海报，跳过单集剧照）。

        Emby Next Gen 推的条目若缺 tvshow.poster，对本进程登记过的在播条目放行
        art["poster"] 这个图位；其它来源的单集剧照照旧不认（海报铁律不变）。"""
        art = item.get("art") or {}
        if itype == "episode":
            got = art.get("tvshow.poster") or ""
            if not got:
                got = self._emby_push_poster(item, art)
            return got
        return (art.get("poster") or art.get("thumb") or art.get("cover")
                or item.get("thumbnail") or "")

    def _emby_push_poster(self, item, art):
        """Emby Gen 在播的单集缺 tvshow.poster 时，回退到登记推送的 art["poster"]。"""
        st = getattr(self, "_emby_play", None)
        if not st or not st.get("id"):
            return ""
        if not self._emby_url_hit(item, st["id"]):
            return ""
        return art.get("poster") or art.get("thumb") or ""

    def _sig(self, item, itype):
        raw = "|".join([str(item.get("file") or ""), itype,
                        str(item.get("title") or ""),
                        str(item.get("season") or ""), str(item.get("episode") or "")])
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def _override_key(self, sig):
        name = (self._overrides or {}).get(sig) or ""
        if not name:
            return ""
        path = os.path.join(OVERRIDE_DIR, name)
        if not os.path.isfile(path):
            return ""
        key = "ov" + sig
        if self._cache_get(key):
            return key
        try:
            with open(path, "rb") as f:
                data = f.read()
        except Exception:
            return ""
        if len(data) < 64:
            return ""
        self._cache_put(key, (data, image_ctype(data)))
        return key

    def _plan_local(self, item, itype, file_path):
        """本地同目录/上级目录里的封面文件。"""
        plans = []
        for pth in local_poster_candidates(file_path, itype, item.get("season")):
            plans.append({"source": u"本地图片", "label": os.path.basename(pth),
                          "file": pth, "path": pth,
                          "reason": u"%s里的 %s" % (
                              u"剧集目录" if os.path.dirname(pth) != os.path.dirname(file_path)
                              else u"当前文件同目录", os.path.basename(pth))})
        return plans

    def _plan_kodi(self, art, itype):
        """Kodi 媒体库里已有的素材。"""
        if itype == "episode":
            order = ["tvshow.poster", "season.poster", "tvshow.fanart",
                     "season.thumb", "tvshow.thumb", "thumb", "fanart"]
        elif itype == "movie":
            order = ["poster", "fanart", "thumb", "keyart", "landscape"]
        else:
            order = ["thumb", "cover", "fanart"]
        plans = []
        for k in order:
            url = (art or {}).get(k) or ""
            if not url:
                continue
            plans.append({"source": u"Kodi 图库", "label": k, "kodi": url,
                          "file": u"Kodi 媒体库 · %s" % k,
                          "reason": u"媒体库里已有的 %s%s" % (
                              k, u"（剧集整体素材）" if k.startswith(("tvshow", "season")) else u"")})
        return plans

    def _build_offer(self, sig, item, itype, title, subtitle, file_path, art, force=False):
        """在后台线程里找候选；主循环 1Hz 轮询不被网络拖住。

        「换不换批次」只看 self.proposal 自己（token + busy），不再用进程级的
        _offer_busy 标记：旧标记和实际批次会错位，导致 token 抖动。

        force=True（用户点「找海报」）必须当场换批、生成新 token 后才返回，
        紧接着的 /api/poster/candidates 才能拿到同一批。旧实现只是置 _force_next、
        等下一轮 1Hz 探测才重建，页面先读到旧 token，确认时必然被判「已过期」。
        """
        with self._offer_lock:
            cur = self.proposal
            if cur and cur.get("sig") == sig:
                if cur.get("busy") and not force:
                    return              # 这一批还在找：等它结束，中途不换 token
                if not force:
                    return              # 已经有一批可用的：token 保持稳定
                self._prev_proposal = cur   # 被替换的旧批次留作确认兜底
            tok = hashlib.sha1((sig + str(time.time())).encode("utf-8")).hexdigest()[:12]
            self.proposal = {"sig": sig, "token": tok, "kind": itype, "title": title,
                             "subtitle": subtitle, "file": file_path,
                             # 原本有没有海报：只有「原本没海报」时下载的海报才允许
                             # 复用到同文件夹的其它剧集（见 apply_offer）
                             "had_poster": bool(self._art_poster_cand(item, itype)),
                             "cands": [], "busy": True}
            self._offer_args = (sig, item, itype, title, subtitle, file_path, art)
        th = threading.Thread(target=self._collect_offer, name="poster",
                              args=(sig, tok, item, itype, title, file_path, art))
        th.daemon = True
        th.start()

    def _collect_offer(self, sig, tok, item, itype, title, file_path, art):
        """多来源并行收集 → 并行下载 → 竖版优先排序 → 编号。只读，不写任何媒体文件。"""
        try:
            name = search_term(item.get("showtitle") or "") or search_term(title) or                 (title or u"")
            tasks = [lambda: self._plan_local(item, itype, file_path),
                     lambda: self._plan_kodi(art, itype),
                     lambda: tvmaze_poster_plans(name),
                     lambda: itunes_poster_plans(itype, title, item)]
            if itype in ("movie", "episode"):
                tasks.append(lambda: bing_poster_plans(name))
            else:
                album = _as_text(item.get("album")).strip()
                artist = _as_text(item.get("artist")).strip()
                tasks.append(lambda: coverart_poster_plans(("%s %s" % (artist, album)).strip() or name))
                tasks.append(lambda: bing_poster_plans(("%s %s" % (artist, album)).strip() or name))

            plans = []
            with ThreadPoolExecutor(max_workers=5) as ex:
                for res in ex.map(lambda f: f(), tasks):
                    plans.extend(res or [])

            def load(p):
                if p.get("path"):
                    try:
                        if os.path.getsize(p["path"]) > 12 * 1024 * 1024:
                            return None
                        with open(p["path"], "rb") as f:
                            return f.read()
                    except Exception:
                        return None
                if p.get("kodi"):
                    got = self.fetch_image(p["kodi"])
                    return got[1][0] if got else None
                u = p.get("url") or ""
                if not u:
                    return None
                data = _http_get(u, timeout=12, limit=8 * 1024 * 1024,
                                 referer=p.get("referer") or "")
                return data if is_image_bytes(data) else None

            if plans:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    datas = list(ex.map(load, plans))
            else:
                datas = []

            cands, seen = [], set()
            for pl, data in zip(plans, datas):
                if not is_image_bytes(data):
                    continue
                h = hashlib.sha1(data).hexdigest()
                if h in seen:
                    continue
                seen.add(h)
                w, hh = image_size(data)
                if w and hh and min(w, hh) < POSTER_MIN_EDGE:
                    continue          # 缩略图太小，放大到海报框会糊
                key = "pc%d%s" % (len(cands), sig)
                self._cache_put(key, (data, image_ctype(data)))
                cands.append({"source": pl.get("source") or u"在线图库",
                              "label": pl.get("label") or "",
                              "file": pl.get("file") or "",
                              "w": w, "h": hh, "aspect": aspect_note(w, hh),
                              "reason": pl.get("reason") or "",
                              "key": key, "bytes": data})

            def score(c):
                w, h = c["w"], c["h"]
                ratio = (w / float(h)) if (w and h) else 1.0
                v = 2.0 if ratio <= 0.80 else (0.6 if ratio <= 1.02 else 0.0)   # 竖版优先
                if c["source"] == u"本地图片":
                    v += 0.6
                elif c["source"] == u"Kodi 图库":
                    v += 0.35
                if w and h:
                    v += min(0.6, (w * h) / 4.0e6)
                return -v

            # 按来源分组，再轮流取：保证各家网站的图都能露脸，而不是被一家刷满
            groups = {}
            for c in cands:
                groups.setdefault(c["source"], []).append(c)
            for g in groups.values():
                g.sort(key=score)
            order = sorted(groups.keys(), key=lambda k: score(groups[k][0]) if groups[k] else 0)
            picked = []
            while len(picked) < POSTER_MAX_CANDS:
                added = False
                for k in order:
                    if groups[k] and len(picked) < POSTER_MAX_CANDS:
                        picked.append(groups[k].pop(0))
                        added = True
                if not added:
                    break
            cands = picked

            cur = self.proposal
            if cur and cur.get("token") == tok:
                cur["cands"] = cands
                cur["busy"] = False
        except Exception as exc:                     # noqa: BLE001
            print("[warn] 找海报失败: %r" % (exc,), file=sys.stderr)
            cur = self.proposal
            if cur and cur.get("token") == tok:
                cur["busy"] = False

    def force_refresh(self):
        """手动点「找海报」：同步重建一批，返回时新 token 已经生效。

        这样前端 refresh 完立刻读候选，拿到的一定是新一批的 token，不会再出现
        「页面拿旧 token、服务端已换新批次」这种假过期。没有可复用的参数时
        （比如刚从空闲切到播放）退回原来的「下一轮探测重找」。
        """
        args = self._offer_args
        if args and args[0] == self._last_sig:
            self._build_offer(args[0], args[1], args[2], args[3],
                              args[4], args[5], args[6], force=True)
        else:
            self._force_next = True
        return {"ok": True}

    def offer(self):
        """给页面看的候选清单（含编号，图片走 /api/poster 代理）。"""
        p = self.proposal
        if not p:
            return {"ok": False, "error": "当前没有正在播放的条目"}
        return {
            "ok": True, "token": p["token"], "kind": p["kind"],
            "title": p["title"], "subtitle": p["subtitle"], "file": p["file"],
            "busy": bool(p.get("busy")),
            "count": len(p.get("cands") or []),
            "cands": [{"i": i, "no": i + 1, "source": c["source"], "label": c["label"],
                       "file": c["file"], "reason": c["reason"],
                       "aspect": c["aspect"], "w": c["w"], "h": c["h"],
                       "thumb": "/api/poster?k=" + urllib.parse.quote(c["key"])}
                      for i, c in enumerate(p.get("cands") or [])],
        }

    def apply_offer(self, token, index):
        """仅在用户点击确认后调用：把所选图片存进插件自己的缓存目录。"""
        tok = str(token or "")
        p = self.proposal
        if not p or p.get("token") != tok:
            prev = self._prev_proposal
            # 页面可能还停在刚被替换的那一批（例如点了「找海报」后新一批还在找）。
            # 只要那批属于同一条目，就按它自己的候选取图：编号与页面看到的完全对应，
            # 不会把这部片的海报写到别的条目上，也就没必要判「过期」。
            if prev and prev.get("token") == tok and prev.get("sig") == self._last_sig \
                    and (not p or p.get("sig") == prev.get("sig")):
                p = prev
            else:
                return {"ok": False, "error": "候选已过期，请重新打开"}
        try:
            c = p["cands"][int(index)]
        except (TypeError, ValueError, IndexError):
            return {"ok": False, "error": "没有这张候选"}
        data = c.get("bytes") or b""
        if len(data) < 64:
            return {"ok": False, "error": "图片读取失败"}
        name = p["sig"] + ".img"
        try:
            os.makedirs(OVERRIDE_DIR, exist_ok=True)
            with open(os.path.join(OVERRIDE_DIR, name), "wb") as f:
                f.write(data)
        except Exception as exc:
            return {"ok": False, "error": "写入失败：%s" % exc}
        self._overrides[p["sig"]] = name
        self._save_overrides()
        # 剧集 + 原本没海报 + 本次是用户点「找海报」下载的 → 记进文件夹索引，
        # 同文件夹里其它「也被判定为剧集、也没有海报」的视频可以复用同一张。
        # 电影/未识别类型不写索引，也就永远借不到这张海报。
        if (p.get("kind") or "") == "episode" and p.get("had_poster") is False:
            folder = poster_folder(p.get("file") or "")
            if folder:
                self._folders[folder] = {"name": name, "kind": "episode",
                                         "ts": round(time.time(), 0)}
                self._save_folders()
        key = "ov" + p["sig"]
        self._cache_put(key, (data, image_ctype(data)))
        self.proposal = None
        self._prev_proposal = None
        return {"ok": True, "key": key, "label": c.get("label") or ""}

    # ---------------- Emby Next Gen 在播状态（4.37）----------------
    # 插件只把条目推给 Emby for Kodi Next Gen，由盒子自己起播与上报进度；
    # 这里只认「正在放的是哪一集」，用于默认音轨/海报/整季上下文与连播。

    def _emby_url_hit(self, item, mid):
        """当前在播的 file 是不是推给 Emby Next Gen 的条目。"""
        if not mid:
            return False
        return str(emby_eid_of((item or {}).get("file") or "")) == str(mid)

    def emby_play_begin(self, mid, psid="", gen_sid=""):
        """起播登记：只维护在播条目/上下文；进度由 Emby Next Gen 自己上报。"""
        self._emby_clear()
        with self.lock:
            self._emby_play = {"id": str(mid), "psid": psid or "",
                               "gen_sid": str(gen_sid or ""), "open": time.time()}
        # 3.51：默认音轨/字幕（用户规则）。令牌 = psid，新推送会作废旧线程。
        self._emby_dt = psid or ""
        threading.Thread(target=self._emby_deftrack, args=(mid, self._emby_dt),
                         daemon=True, name="emby-deftrack").start()

    def _emby_clear(self):
        with self.lock:
            self._emby_play = None

    def _emby_ctx_begin(self, meta, mid, psid, gen_sid):
        """单集推送时后台建整季播放上下文，后续集按 KodiId 追加到 Kodi 队列。

        4.37 新规则：队列只放 Emby Next Gen 的 KodiId，由 Emby Next Gen 自己
        解析媒体、起播与上报进度。"""
        def work():
            try:
                sid = str(meta.get("series_id") or "")
                season_id = str(meta.get("season_id") or "")
                if not sid or not season_id or not gen_sid:
                    return
                r = emby_client.episodes(sid, season_id)
                rows = r.get("items") or []
                if len(rows) < 2:
                    return
                idx = next((i for i, e in enumerate(rows)
                            if str(e.get("id") or "") == str(mid)), -1)
                if idx < 0:
                    return
                kmap = emby_client.emby_gen_kodi_map(
                    gen_sid, [e.get("id") for e in rows], "Episode") or {}
                items = []
                for e in rows:
                    eid = str(e.get("id") or "")
                    items.append({
                        "file": "",
                        "title": str(e.get("name") or ""),
                        "se": str(e.get("ep") or ""),
                        "season": e.get("season"),
                        "episode": e.get("episode"),
                        "showtitle": str(e.get("series") or meta.get("series_name") or ""),
                        "watched": bool(e.get("played")),
                        "emby_id": eid,
                        "kodi_id": int(kmap.get(eid) or 0),
                    })
                with self.lock:
                    self._pl_gen += 1          # 作废可能还在跑的 115 补队列线程
                    self._ctx = {"items": items, "mode": "episode", "media": "video",
                                 "ts": time.time(), "enq_start": 0, "enq_end": 0,
                                 "last": idx, "last_ts": time.time(),
                                 "pan_local": False,
                                 "cmd_index": idx, "cmd_ts": time.time()}
                threading.Thread(target=self._emby_fill_queue, args=(items, idx),
                                 daemon=True, name="emby-fillq").start()
            except Exception:                  # noqa: BLE001 —— 上下文只是增强，失败不响推送
                pass
        threading.Thread(target=work, daemon=True, name="emby-ctx").start()

    def _emby_fill_queue(self, items, idx):
        """等本条起播稳住后，把同季后续集按 Emby Next Gen 的 KodiId 补进队列。

        未同步到 Kodi 媒体库的条目暂不入队（宁可不补，也不塞旧直链破坏新规则）。"""
        want_eid = str((items[idx] or {}).get("emby_id") or "")
        players = []
        for _ in range(45):                    # 最多等 45s：等我们这条流真的起来
            time.sleep(1.0)
            try:
                players = kodi_call("Player.GetActivePlayers") or []
                if not players:
                    continue
                it = (kodi_call("Player.GetItem", {
                    "playerid": players[0].get("playerid", 1),
                    "properties": ["file"]}) or {}).get("item", {}) or {}
            except KodiError:
                continue
            except Exception:                  # noqa: BLE001
                continue
            if want_eid and self._emby_url_hit(it, want_eid):
                break
        else:
            return
        try:
            props = kodi_call("Player.GetProperties", {
                "playerid": players[0].get("playerid", 1),
                "properties": ["playlistid"]}) or {}
            qid = int(props.get("playlistid") or 1)
            pl = kodi_call("Playlist.GetItems", {
                "playlistid": qid, "limits": {"start": 0, "end": 0}}) or {}
            qsize = int((pl.get("limits") or {}).get("total") or 0)
        except KodiError:
            return
        except Exception:                      # noqa: BLE001
            return
        if qsize > 1:
            return                             # 队列不是我们独占的：不乱补
        added = 0
        for i in range(idx + 1, len(items)):
            try:
                kid = int((items[i] or {}).get("kodi_id") or 0)
                if not kid:
                    print("[emby] 下一集尚未同步到 Kodi 库，暂不入队：%s"
                          % ((items[i] or {}).get("title") or ""))
                    break
                kodi_call("Playlist.Add", {
                    "playlistid": qid, "item": {"episodeid": kid}})
                added += 1
            except KodiError:
                break
        with self.lock:
            ctx = self._ctx
            if ctx and ctx.get("items") is items:
                ctx["enq_start"], ctx["enq_end"] = idx, idx + 1 + added

    # ------------- 3.51 Emby 推送起播的默认音轨/字幕（用户 2026-12-07 规则） -------------
    # 音频：按片的制作国家选同语言轨（同语言多条选编码/声道最好的）；中国片一律国语；
    #       原声语言轨不存在 → 退而选剩下音效最好的一条。
    #       4.28：仅 Emby 推送（有制作国元数据）走"按语言选"；115/本地/盒子原生
    #       只拿到片名/文件名，中文片名多是外语片译名，不再据此判 zh，置空后按音效
    #       最好的选，避免英语原声被低码率国语配音顶掉。ja/ko/en 字形仍可靠保留。
    # 字幕优先级：简体特效 → 简英(日/韩)特效 → 简体 → 简英(日/韩)；
    #       标签不全时带「简/中文/chs/chi」就当简体；一条中文迹象都没有 → 不自动挂。
    # 都只是默认值：起播后用户手动切轨（web 面板 / 遥控）照旧生效。
    _ACODEC_RANK = {"truehd": 10, "dtshd": 9, "dtsma": 9, "dtsx": 9, "pcm": 9,
                    "flac": 8, "eac3": 7, "dca": 7, "ac3": 6, "dts": 5,
                    "aac": 4, "mp3": 2}

    @staticmethod
    def _audio_score(t):
        """音效质量分：编码档位优先（无损 > 有损），再比声道数。

        Kodi 的 codec 名常带后缀（truehd_atmos / dtshd_ma_x），必须按前缀匹配。"""
        codec = str(t.get("codec") or "").lower()
        rank = 1
        for prefix, sc in (("truehd", 10), ("dtshd", 9), ("dtsma", 9), ("dtsx", 9),
                           ("pcm", 9), ("flac", 8), ("eac3", 7), ("dca", 7),
                           ("ac3", 6), ("dts", 5), ("aac", 4), ("mp3", 2)):
            if codec.startswith(prefix):
                rank = sc
                break
        try:
            ch = int(t.get("channels") or 0)
        except (TypeError, ValueError):
            ch = 0
        return (rank, ch)

    @staticmethod
    def _audio_lang_hit(t, lang):
        name = str(t.get("name") or "")
        code = str(t.get("language") or "").lower()
        if lang == "zh":
            low = name.lower()
            # 4.24：Kodi 常把粤语也标成 language=chi，光看码会把粤语当国语选中
            # （力王：#0 粵語 truehd 与 #1 国语 truehd 同分，max 取靠前 → 误选粤语）。
            # 先按轨名/码识别粤语并排除，再判国语。粤语特征：粵/粤/广东话/Cantonese/yue。
            cantonese = ("粵" in name or "粤" in name or "廣東話" in name
                         or "广东话" in name or "cantonese" in low
                         or "yue" in low or code in ("yue", "yuw", "ctn", "cant"))
            if cantonese:
                return False
            return ("国语" in name or "普通话" in name or "中配" in name
                    or "mandarin" in low
                    or code in ("chi", "zho", "zh", "chs", "cmn"))
        if lang == "ja":
            return ("日语" in name or "日本語" in name or code in ("jpn", "ja"))
        if lang == "ko":
            return ("韩" in name or "朝鲜" in name or code in ("kor", "ko"))
        if lang == "en":
            return ("英语" in name or "english" in name.lower()
                    or code in ("eng", "en"))
        return bool(lang) and code.startswith(lang)

    @staticmethod
    def _audio_is_mix(t):
        """轨名标注「混音」（混音 / 国粤混音）—— 多语言混合轨，不是纯国语。"""
        name = str(t.get("name") or "")
        return "混音" in name or "混聲" in name or "mixed" in name.lower()

    @staticmethod
    def _audio_is_cantonese_name(t):
        """轨名或语言码标注粤语。"""
        name = str(t.get("name") or "")
        code = str(t.get("language") or "").lower()
        low = name.lower()
        return ("粵" in name or "粤" in name or "廣東話" in name
                or "广东话" in name or "cantonese" in low
                or "yue" in low or code in ("yue", "yuw", "ctn", "cant"))

    @classmethod
    def _audio_pure_mandarin(cls, t):
        """轨名明确写国语/普通话/中配，且不带混音、粤语字样。"""
        name = str(t.get("name") or "")
        low = name.lower()
        if not ("国语" in name or "國語" in name or "普通话" in name
                or "普通話" in name or "中配" in name or "mandarin" in low):
            return False
        return not (cls._audio_is_mix(t) or cls._audio_is_cantonese_name(t))

    @classmethod
    def _audio_all_zh(cls, auds):
        """全部音轨都是中文片源标注（语言码为中文，或无码但轨名带中文标注）。

        只有这种片源才在回退时优先纯国语轨；外语片只要有一条非中文轨
        （en/ja/ko 或未标注的英文原名轨），就仍按音效评分选原声。"""
        if not auds:
            return False
        zh_codes = ("chi", "zho", "zh", "chs", "cht", "cmn",
                    "yue", "yuw", "ctn", "cant")
        zh_names = ("国语", "國語", "粤", "粵", "普通话", "普通話", "中配",
                    "混音", "混聲", "中文", "广东话", "廣東話",
                    "mandarin", "cantonese", "chinese")
        for t in auds:
            code = str(t.get("language") or "").lower()
            if code in zh_codes:
                continue
            low = str(t.get("name") or "").lower()
            if code in ("", "und", "unknown") and any(k in low for k in zh_names):
                continue
            return False
        return True

    @staticmethod
    def _sub_pick(subs):
        """按用户优先级挑默认字幕，返回 index；没有中文迹象 → None（不自动挂）。

        「简体」判定同时看内嵌 Title 和 Kodi DisplayTitle/语言码；
        带「繁/cht」的繁体轨不算简体。"""
        def parts(t):
            name = str(t.get("name") or "")
            code = str(t.get("language") or "").lower()
            return name, code, (name + " " + code).lower()

        def is_simple(p):
            name, code, low = p
            if "繁" in name or code == "cht":
                return False
            # 3.53 放宽：轨名写法不止「简体」一种 ——「简体中字」的「中字」、
            # 英文写的「Simplified」都算简体迹象（惊声尖笑系列用户实测反馈）。
            return ("简" in name or "中文" in name or "中字" in name
                    or "simplified" in low
                    or "chs" in low
                    or code in ("chi", "zho", "chs"))

        def is_dual(p):
            name, code, low = p
            return ("英" in name or "日" in name or "韩" in name
                    or code in ("eng", "jpn", "kor"))

        def is_eff(p):
            name, code, low = p
            return "特效" in name or "sign" in low

        def is_guopei(p):
            name, code, low = p
            # 4.25：字幕名带「国配/國配/国语配」= 国配字幕，和国语音轨一致。
            return ("国配" in name or "國配" in name or "国语配" in name
                    or "國語配" in name or "guopei" in low)

        # 4.30（用户 2026-12-15）：特效字幕优先于所有普通字幕。
        # 旧规则把「国配简体普通」排在「非国配简体特效」之前，导致普通字幕赢了特效。
        # 现在特效是第一优先级：任何特效字幕（国配/非国配、双语/单语）都排在所有
        # 普通字幕之前；特效内部仍按「国配优先、单语优先双语」的既有顺序。
        # 简体是硬前提：繁体（含「繁」/cht）被 is_simple 挡掉，绝不选中。
        for need_eff in (True, False):
            for guopei in (True, False):
                for need_dual in (False, True):
                    for t in subs or []:
                        p = parts(t)
                        if is_simple(p) and is_guopei(p) == guopei and \
                                is_dual(p) == need_dual and is_eff(p) == need_eff:
                            return t.get("index")
        return None

    def _emby_deftrack(self, mid, token):
        """Emby 推送起播后等流枚举出来，再按上面的规则切默认轨（后台线程）。

        token = 本次推送的 psid：又来了新推送就把老线程作废，别抢新流的轨。"""
        def ours():
            try:
                for p in kodi_call("Player.GetActivePlayers") or []:
                    pid = p.get("playerid")
                    it = (kodi_call("Player.GetItem", {
                        "playerid": pid, "properties": ["file"]}) or {}).get("item", {})
                    if self._emby_url_hit(it or {}, mid):
                        return pid
            except Exception:                     # noqa: BLE001
                pass
            return None

        pid = None
        for _ in range(60):                    # 起播+缓冲，最多等 60s
            if getattr(self, "_emby_dt", "") != token:
                return
            pid = ours()
            if pid is not None:
                break
            time.sleep(1.0)
        if pid is None:
            return
        try:
            lang = emby_client.production_lang(mid)
        except Exception:                     # noqa: BLE001
            lang = ""
        self._apply_deftrack(pid, lang, token, tag="emby",
                             stale=lambda: getattr(self, "_emby_dt", "") != token)

    def _apply_deftrack(self, pid, lang, token, tag="", stale=None):
        """通用默认轨执行体：等流枚举 → 按语言选原声音轨 → 按优先级选字幕。

        Emby（制作国语言）和 115/本地/盒子原生（片名推断语言）共用这一套，
        四条起播路径选轨规则完全一致。stale() 返回 True 时作废（换片/新推送）。"""
        full = {}
        # 4.22：无感切轨 —— 首轮立刻查一次（OnAVStart 时流已枚举好，0 延迟）；
        # 没枚举出来再以 0.2s 短间隔轮询（原 1s 太慢，用户能听出跳变）。
        for _ in range(120):                   # 最多 ~24s，覆盖冷启动/网络片源
            if stale and stale():
                return
            try:
                full = kodi_call("Player.GetProperties", {
                    "playerid": pid,
                    "properties": ["audiostreams", "subtitles",
                                   "currentaudiostream", "currentsubtitle",
                                   "subtitleenabled"]}) or {}
            except KodiError:
                return
            except Exception:                 # noqa: BLE001
                full = {}
            if full.get("audiostreams"):
                break
            time.sleep(0.2)
        if stale and stale():
            return
        auds = full.get("audiostreams") or []
        subs = full.get("subtitles") or []
        # 4.22 无感：当前已是目标轨/字幕就不调用 Set*，避免重复设置造成跳变。
        cur_a = full.get("currentaudiostream") or {}
        cur_a_idx = cur_a.get("index")
        cur_s = full.get("currentsubtitle") or {}
        cur_s_idx = cur_s.get("index")
        sub_on = bool(full.get("subtitleenabled"))
        cands = [t for t in auds if self._audio_lang_hit(t, lang)] if lang else []
        if not cands:
            # 4.40（用户 2026-12-16）：回退到「音效最好」之前，先看片源是不是全是
            # 中文轨（港片 / 国产片）。是的话优先轨名写明国语 / 普通话 / 中配的纯
            # 国语轨，别让同规格（DTS-HD MA 6ch）的「混音」轨靠列表靠前被 max 取走
            # （Treasure.Hunt.1994 英文文件名 → lang=en 匹配不到英语轨 → 回退选中 #1 混音）。
            # 外语片只要存在非中文语言轨就不走这条，仍按音效评分选原声，国语配音
            # 不会顶掉英语原声（4.28 口径不变）。
            if self._audio_all_zh(auds):
                pure = [t for t in auds if self._audio_pure_mandarin(t)]
                if pure:
                    cands = pure
                else:
                    cands = [t for t in auds
                             if not (self._audio_is_mix(t)
                                     or self._audio_is_cantonese_name(t))] or auds
            if not cands:
                cands = auds                  # 没有原声语言轨：选剩下音效最好的
        elif str(lang).lower() == "zh":
            # Emby 中国片：国语候选里若同时有「混音」与「国语」，优先纯国语轨。
            pure = [t for t in cands if self._audio_pure_mandarin(t)]
            if pure:
                cands = pure
        if cands:
            best = max(cands, key=self._audio_score)
            bi = best.get("index")
            if bi == cur_a_idx:
                print("[%s] 音轨已在 #%s，跳过（无跳变）" % (tag or "deftrack", bi))
            else:
                try:
                    kodi_call("Player.SetAudioStream",
                              {"playerid": pid, "stream": bi})
                    print("[%s] 默认音轨 lang=%r → #%s %r"
                          % (tag or "deftrack", lang, bi, best.get("name")))
                except KodiError as exc:
                    print("[%s] 默认音轨切换失败：%r" % (tag or "deftrack", exc))
        sidx = self._sub_pick(subs)
        if sidx is None:
            pass                              # 规则内没有合适字幕：保持原状
        elif sidx == cur_s_idx and sub_on:
            print("[%s] 字幕已在 #%s，跳过（无跳变）" % (tag or "deftrack", sidx))
        else:
            try:
                kodi_call("Player.SetSubtitle",
                          {"playerid": pid, "subtitle": sidx, "enable": True})
                print("[%s] 默认字幕 → #%s" % (tag or "deftrack", sidx))
            except KodiError as exc:
                print("[%s] 默认字幕切换失败：%r" % (tag or "deftrack", exc))

    def _start_deftrack(self, item, pid, tag="deftrack"):
        """非 Emby 起播设轨入口（轮询 _probe 与 Kodi OnAVStart 通知桥共用）。

        按条目 sig 认新片（每片只起一次、换片作废上一个、不覆盖手动切轨），
        片名/文件名推断语言，起线程走 _apply_deftrack。返回是否真正起线程。
        通知桥和轮询都可能命中同一片，靠 _deftrack_sig 去重，谁先到谁设。"""
        if not item:
            return False
        try:
            sig = self._sig(item, item.get("type") or "movie")
        except Exception:                     # noqa: BLE001
            return False
        if not sig:
            return False
        # 多入口去重：sig 检查→占位必须原子，避免 fast/轮询/事件桥抢同一片各起一线程
        lock = getattr(self, "_dt_lock", None)
        if lock is not None:
            lock.acquire()
        try:
            if getattr(self, "_deftrack_sig", "") == sig:
                return False
            # Emby Gen 流：本条由 _emby_deftrack 选轨，这里不重复
            st = getattr(self, "_emby_play", None)
            if st and is_emby_gen_url((item or {}).get("file")):
                self._emby_gen_adopt(item)
                self._deftrack_sig = sig
                return False
            self._deftrack_sig = sig          # 先占位，防其他入口重复
        finally:
            if lock is not None:
                lock.release()
        token = sig
        # 片名 / 文件名 → 推断语言（ja/ko/en；zh 一律置空 → 选音效最好）
        # 4.28：中文片名绝大多数是外语片的译名，按字形判成 zh 会把英语原声轨
        # 过滤掉，误选音质更差的国语配音轨（CoreELEC 盒子上英语片被切国语就是这条
        # 路径）。中文不再当作可靠的语言信号，置空后由 _apply_deftrack 在全部
        # 音轨里挑音效最好的。Emby 推送走 production_lang（制作国/原文片名/
        # 演员表），不受此处影响，真国产片的国语优先仍由那条路径保证。
        src = (item.get("title") or item.get("label")
               or item.get("file") or item.get("path") or "")
        try:
            lang = emby_client._script_lang(src)
        except Exception:                     # noqa: BLE001
            lang = ""
        if lang == "zh":
            lang = ""
        threading.Thread(
            target=self._apply_deftrack,
            args=(pid, lang, token, tag),
            kwargs={"stale": lambda: getattr(self, "_deftrack_sig", "") != token},
            daemon=True, name="generic-deftrack").start()
        return True

    def _maybe_deftrack(self, item, pid, ptype):
        """4.21（用户 2026-12-13）：默认音轨/字幕推广到所有起播来源。

        Emby 推送/队列接播走 emby_play_begin → _emby_deftrack（制作国语言）；
        这里补上其余三条 —— 115 网盘播放/推送、盒子原生播放、文件夹播放：
        在轮询里按播放条目 sig 认出新片，用片名/文件名推断语言，复用
        _apply_deftrack 同一套选轨规则。规则细节见 5823 注释。

        4.22：主轮询退化为兜底（1s），主路径改由 OnAVStart 通知桥即时触发，
        实现无感切轨。只认视频；Emby 流跳过（交给 _emby_deftrack）。"""
        if ptype == "audio" or ptype == "picture":
            return
        self._start_deftrack(item, pid, tag="deftrack")

    def _on_avstart(self, playerid):
        """4.22：Kodi Player.OnAVStart 通知回调 —— 出画面瞬间设默认轨。

        通知桥从 9090 收到事件后立即取 Player.GetItem，走与轮询相同的
        _start_deftrack。此时流通常已枚举好，_apply_deftrack 首轮即命中，
        全程无 1s 轮询延迟，用户无感。_deftrack_sig 保证不与轮询重复设轨。"""
        if WATCHER is None or self is not WATCHER:
            return
        try:
            # 只用 Kodi 支持的字段（path/type 作为 properties 会被 JSONRPC 判非法）
            res = kodi_call("Player.GetItem", {
                "playerid": playerid,
                "properties": kodi_list_fields(),
            }) or {}
        except Exception:                     # noqa: BLE001
            return
        item = (res.get("item") or {}) if isinstance(res, dict) else {}
        if not item:
            return
        # 音乐/图片不碰（音轨字幕规则只针对影片）
        itype = item.get("type") or ""
        if itype in ("audio", "song", "picture"):
            return
        if itype not in KIND_LABEL:
            itype = "movie"
        src_name = (item.get("file") or item.get("label")
                    or item.get("title") or "")
        if itype in ("movie", "episode") and looks_like_episode(src_name):
            itype = "episode"
        # ARM(CoreELEC/Amlogic)：Kodi/Emby Gen 界面直接切集时，
        # 在 onAVStarted 立刻停播并重建为从界面起的干净起播，避开 5s 后的 DV 黑屏。
        try:
            if self._arm_guard_direct_switch(
                    playerid, item, itype, self._sig(item, itype)):
                return
        except Exception as exc:              # noqa: BLE001
            print("[warn] ARM 直接切集守卫失败: %r" % (exc,), file=sys.stderr)
        # 4.37：Emby Next Gen 自动接下一集（/api/emby/play 推的整季队列）时，
        # 在通知桥这里就认出新的 Emby 条目并切换到制作国语言选轨。
        self._emby_gen_adopt(item)
        self._marker_on_avstart(playerid, item)
        self._start_deftrack(item, playerid, tag="avstart")

    def _emby_gen_adopt(self, item):
        """当前在播若已是下一集 Emby Next Gen 代理流，则更新在播状态并重选默认轨。"""
        st = getattr(self, "_emby_play", None)
        if not st:
            return False
        f = (item or {}).get("file") or ""
        if not is_emby_gen_url(f):
            return False
        eid = str(emby_eid_of(f) or "")
        if not eid:
            return False
        if str(st.get("id") or "") == eid:
            return True
        with self.lock:
            if getattr(self, "_emby_play", None) is not st:
                return True
            st["id"] = eid
        tok = "%s:%s" % (st.get("psid") or "gen", eid)
        self._emby_dt = tok
        threading.Thread(target=self._emby_deftrack, args=(eid, tok),
                         daemon=True, name="emby-deftrack").start()
        print("[emby] Emby Next Gen 接播 → 条目 %s" % eid)
        return True

    def _emby_tick(self, item, props):
        """轮询钩子：只维护「哪一集在播 + 默认轨」，不向 Emby 上报任何进度。"""
        st = getattr(self, "_emby_play", None)
        if st is None:
            return
        if item is None:                   # 播放器没了 → 结束
            if time.time() - st["open"] > 20:
                self._emby_clear()
            return
        if not self._emby_url_hit(item, st["id"]):
            if self._emby_gen_adopt(item):
                return
            if time.time() - st["open"] > 90:
                self._emby_clear()
            return

    def _marker_reset(self):
        """停止播放 / 切到非剧集时清空本次播放的提示状态。"""
        lock = getattr(self, "_mk_lock", None)
        if lock is None:
            lock = self._mk_lock = threading.RLock()
        with lock:
            self._mk_sig = ""
            self._mk_cur = None
            self._mk_from_head = False
            self._mk_dismissed = set()
            self._mk_credits_shown = False
            self._mk_intro_skipped = False
            self._mk_credits_skipped = False
            self._mk_started_at = 0.0
            self._mk_pid = 0
            self._mk_item = {}

    def _marker_auto_next_once(self, sig, key, season, ep, pid, item):
        """4.39：首次标记片尾 2 秒后，确认仍在同一集就自动切下一集。"""
        try:
            with self._mk_lock:
                if not sig or self._mk_sig != sig:
                    return False
                cur = self._mk_cur or {}
                if (cur.get("key") != key or str(cur.get("season")) != str(season)
                        or str(cur.get("ep")) != str(ep)):
                    return False
                data = self._marker_data if self._marker_data is not None else markers_load()
                seas = ((((data.get("shows") or {}).get(key) or {})
                         .get("seasons") or {}).get(str(season)) or {})
                if int(seas.get("credits_lead") or 0) <= 0:
                    return False
                self._mk_credits_skipped = True
            players = kodi_call("Player.GetActivePlayers") or []
            if not players:
                return False
            cur_pid = int(players[0].get("playerid") or 1)
            if pid and cur_pid != int(pid):
                return False
            ok = self._marker_skip_credits(cur_pid, item or {})
            print("[markers] 首次标记片尾 → 2 秒后自动播放下一集（%s）"
                  % ("已切换" if ok else "没有下一集或切换失败"))
            return bool(ok)
        except Exception as exc:                  # noqa: BLE001
            print("[warn] 首次标记片尾后自动播放下一集失败: %r" % (exc,),
                  file=sys.stderr)
            return False

    def _marker_schedule_auto_next(self, sig, mk, pid, item):
        """4.39：首次标记片尾后延迟 2 秒自动切下一集（不阻塞控制接口）。"""
        if getattr(self, "_stop", True):
            return None
        key = mk.get("key")
        season = mk.get("season")
        ep = mk.get("ep")

        def work():
            time.sleep(MARKER_AUTO_NEXT_DELAY)
            self._marker_auto_next_once(sig, key, season, ep, pid, item)

        t = threading.Thread(target=work, daemon=True, name="marker-auto-next")
        t.start()
        return t

    def _intro_seek_soon(self, intro, plid=None, pos_index=None, gen=None):
        """4.37：列表起播（Player.Open 的 playlist 位置不吃 resume 参数）后
        以 50ms 间隔在播放器就绪的第一时间 Seek 到片头结束点，避免等 1s 轮询。"""
        intro = int(intro or 0)
        if intro <= 0:
            return

        def work():
            deadline = time.time() + 15.0
            hms = {"hours": intro // 3600, "minutes": (intro % 3600) // 60,
                   "seconds": intro % 60, "milliseconds": 0}
            while time.time() < deadline:
                if gen is not None and gen != self._pl_gen:
                    return
                try:
                    players = kodi_call("Player.GetActivePlayers") or []
                    if not players:
                        time.sleep(0.05)
                        continue
                    pid = players[0].get("playerid", 1)
                    if plid is not None:
                        props = kodi_call("Player.GetProperties", {
                            "playerid": pid,
                            "properties": ["position", "playlistid"],
                        }) or {}
                        if int(props.get("playlistid", -1)) != int(plid):
                            time.sleep(0.05)
                            continue
                        if (pos_index is not None
                                and int(props.get("position", -1)) != int(pos_index)):
                            time.sleep(0.05)
                            continue
                    kodi_call("Player.Seek", {
                        "playerid": pid,
                        "value": {"time": hms},
                    })
                    print("[markers] 列表起播立即跳过片头 → %ds" % intro)
                    return
                except Exception:             # noqa: BLE001 —— 播放器还没起来，继续等
                    time.sleep(0.05)

        threading.Thread(target=work, daemon=True, name="intro-seek").start()

    def _marker_on_avstart(self, playerid, item):
        """4.37：起播瞬间（onAVStarted）立刻跳过已标记片头。

        Emby Next Gen 自己发起 Player.Open，插件拿不到 options.resume；这里在
        AV 刚就绪的第一时间做一次绝对时间 Seek，不等 1s 轮询。由插件自己
        Player.Open 的路径会提前带 resume，到这里时位置已在片头结束点，不再 Seek。"""
        try:
            if not item:
                return
            itype = item.get("type") or "movie"
            if itype in ("audio", "song", "picture"):
                return
            if itype == "unknown" or itype not in KIND_LABEL:
                itype = "movie"
            src_name = (self._pan_name_of(item) or item.get("file")
                        or item.get("path") or "")
            if itype in ("movie", "episode") and looks_like_episode(src_name):
                itype = "episode"
            if itype != "episode":
                return
            intro = marker_intro_seconds(item, "episode", src_name)
            if intro < MARKER_MIN_INTRO:
                return
            props = kodi_call("Player.GetProperties", {
                "playerid": playerid,
                "properties": ["time", "totaltime"],
            }) or {}
            pos = hms_seconds(props.get("time") or {})
            dur = hms_seconds(props.get("totaltime") or {})
            if dur and intro >= dur:
                return
            if pos + 2 >= intro:
                return
            kodi_call("Player.Seek", {
                "playerid": playerid,
                "value": {"time": {"hours": intro // 3600,
                                   "minutes": (intro % 3600) // 60,
                                   "seconds": intro % 60,
                                   "milliseconds": 0}},
            })
            print("[markers] 起播瞬间无感跳过片头 → %ds（%s）"
                  % (intro, source_basename(src_name) or item.get("title") or ""))
        except Exception as exc:                  # noqa: BLE001
            print("[warn] 起播瞬间跳过片头失败: %r" % (exc,), file=sys.stderr)

    @staticmethod
    def _marker_queue_row_item(row):
        """Kodi 队列行 → Playlist.Add 用的 item（库剧集用 episodeid，其它用 file）。"""
        row = row or {}
        try:
            kid = int(row.get("id") or 0)
        except (TypeError, ValueError):
            kid = 0
        if str(row.get("type") or "") == "episode" and kid > 0:
            return {"episodeid": kid}
        f = str(row.get("file") or "")
        return {"file": f} if f else None

    def _marker_queue_row_target(self, row):
        """队列下一行 → {item, intro}；用于片尾切下一集时起播前带 resume。"""
        row = row or {}
        try:
            kid = int(row.get("id") or 0)
        except (TypeError, ValueError):
            kid = 0
        if kid > 0 and str(row.get("type") or "").lower() in ("episode", ""):
            ep = {}
            try:
                d = kodi_call("VideoLibrary.GetEpisodeDetails", {
                    "episodeid": kid,
                    "properties": ["file", "title", "showtitle", "season", "episode"],
                }) or {}
                ep = (d.get("episodedetails") or {}) if isinstance(d, dict) else {}
            except Exception:                     # noqa: BLE001
                ep = {}
            if ep:
                intro = marker_intro_for_open(
                    ep.get("file") or row.get("file") or "",
                    ep.get("title") or row.get("title") or "",
                    season=ep.get("season"), episode=ep.get("episode"),
                    showtitle=ep.get("showtitle") or "")
                return {"item": {"episodeid": kid}, "intro": intro}
        f = str(row.get("file") or "")
        if not f:
            return None
        intro = marker_intro_for_open(f, row.get("title") or "")
        return {"item": {"file": f}, "intro": intro}

    @staticmethod
    def _arm_display_mode():
        """ARM(CoreELEC/Amlogic) 当前 HDMI 显示模式；读不到返回空串。"""
        try:
            with open("/sys/class/display/mode", "r", encoding="utf-8") as fh:
                return fh.read().strip()
        except OSError:
            return ""

    @staticmethod
    def _arm_bridge_post(path, obj, timeout=1.5):
        """POST 到 Kodi 进程内 service.py 的本地桥（cover / builtin）。"""
        if not IS_ARM:
            return False
        try:
            base = bridge_base()
            if not base:
                return False
            raw = json.dumps(obj).encode("utf-8")
            req = urllib.request.Request(
                base + path, data=raw, method="POST",
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=timeout).read()
            return True
        except Exception:                                 # noqa: BLE001
            return False

    def _arm_cover(self, show):
        """通知 Kodi 进程内 service.py 显示/关闭全屏纯黑遮罩（不露出皮肤主界面）。"""
        self._arm_bridge_post("/cover", {"show": bool(show)})

    def _arm_activate_fullscreen(self):
        """停播再 Player.Open 后 Kodi 可能停在主界面后台播放，显式切到全屏视频窗口。"""
        self._arm_bridge_post("/builtin",
                              {"cmd": "ActivateWindow(fullscreenvideo)"})

    @staticmethod
    def _arm_hms_seconds(hms):
        try:
            return (int(hms.get("hours") or 0) * 3600
                    + int(hms.get("minutes") or 0) * 60
                    + int(hms.get("seconds") or 0))
        except Exception:                                 # noqa: BLE001
            return 0

    def _arm_reveal_fullscreen(self):
        """桥内关遮罩并循环 ActivateWindow(fullscreenvideo)，返回是否成功。"""
        if not IS_ARM:
            return False
        try:
            base = bridge_base()
            if not base:
                return False
            req = urllib.request.Request(
                base + "/reveal_fullscreen", data=b"{}", method="POST",
                headers={"Content-Type": "application/json"})
            data = urllib.request.urlopen(req, timeout=4.0).read()
            return bool((json.loads(data.decode("utf-8") or "{}") or {}).get("ok"))
        except Exception:                                 # noqa: BLE001
            return False

    def _arm_reveal_when_playing(self, timeout=10.0):
        """等新视频真正出进度 → 桥内关遮罩并强制全屏视频；超时兜底关闭遮罩。"""
        deadline = time.time() + timeout
        playing = False
        while time.time() < deadline:
            try:
                pls = kodi_call("Player.GetActivePlayers", {}) or []
            except Exception:                             # noqa: BLE001
                pls = []
            if pls:
                try:
                    pid = int((pls[0] or {}).get("playerid") or 1)
                    pr = kodi_call("Player.GetProperties", {
                        "playerid": pid, "properties": ["time", "totaltime"]}) or {}
                    if (self._arm_hms_seconds(pr.get("time") or {}) > 0
                            or self._arm_hms_seconds(pr.get("totaltime") or {}) > 0):
                        playing = True
                        break
                except Exception:                         # noqa: BLE001
                    pass
            time.sleep(0.1)
        if playing:
            # 关遮罩和 ActivateWindow 必须由同一个 Kodi 进程线程紧挨着做：
            # 模态遮罩还没完全退出时单独发 ActivateWindow 会被忽略，最终停在主界面。
            if self._arm_reveal_fullscreen():
                return
        self._arm_cover(False)
        if playing:
            # 兜底：重试激活全屏视频窗口，避免停在皮肤主界面后台播放
            for _ in range(8):
                time.sleep(0.25)
                self._arm_activate_fullscreen()
                try:
                    g = kodi_call("GUI.GetProperties", {
                        "properties": ["currentwindow", "fullscreen"]}) or {}
                    if g.get("fullscreen"):
                        break
                except Exception:                         # noqa: BLE001
                    pass

    def _arm_stop_wait_gui(self, max_wait=3.2):
        """ARM 上停掉当前播放，并等 HDMI 显示模式退回界面（1080p 系）再返回。"""
        if not IS_ARM:
            return False
        before = self._arm_display_mode()
        try:
            players = kodi_call("Player.GetActivePlayers", {}) or []
        except Exception:                                 # noqa: BLE001
            players = []
        if not players:
            return False
        # 先盖纯黑遮罩，再停播：避免等待显示模式回界面期间露出皮肤主界面
        self._arm_cover(True)
        try:
            pid = int((players[0] or {}).get("playerid") or 1)
            kodi_call("Player.Stop", {"playerid": pid})
        except Exception as exc:                          # noqa: BLE001
            print("[warn] ARM 切集前停止当前播放失败: %r" % (exc,),
                  file=sys.stderr)
            self._arm_cover(False)
            return False
        # 1) 等播放器退出（另一台盒子实测约 0.9s）
        deadline = time.time() + 1.6
        while time.time() < deadline:
            try:
                if not (kodi_call("Player.GetActivePlayers", {}) or []):
                    break
            except Exception:                             # noqa: BLE001
                break
            time.sleep(0.08)
        # 2) 等 HDMI 模式从片源模式退回界面模式（另一台盒子实测约 2s，2160p→1080p60hz）
        if before and before.startswith("1080p60"):
            time.sleep(0.25)                              # 本来就在界面模式，无需等模式变化
        elif not before:
            time.sleep(1.8)                               # 没有 mode 节点时的保守等待
        else:
            deadline = time.time() + max_wait
            while time.time() < deadline:
                mode = self._arm_display_mode()
                if not mode or (mode != before and mode.startswith("1080p")):
                    break
                time.sleep(0.08)
        print("[arm] 停播并等待显示模式恢复（%s → %s）"
              % (before or "?", self._arm_display_mode() or "?"))
        return True

    def _arm_prepare_switch(self, max_wait=3.2):
        """仅 ARM(CoreELEC/Amlogic)：插件主动切集前先停播并等显示模式回界面。

        x86 盒子，以及当前已是 1080p60hz 界面/音频状态时不做任何事。"""
        if not IS_ARM:
            return False
        before = self._arm_display_mode()
        if before and before.startswith("1080p60"):
            return False
        stopped = self._arm_stop_wait_gui(max_wait=max_wait)
        if stopped:
            # 接下来的新起播是本插件重建的干净起播，不要再被直接切集守卫拦截
            self._arm_expected_av_ts = time.time() + 12.0
            # 等调用方 Player.Open 后新视频起来，再关闭黑屏遮罩
            threading.Thread(target=self._arm_reveal_when_playing,
                             args=(10.0,), daemon=True,
                             name="arm-reveal").start()
        return stopped

    def _arm_guard_direct_switch(self, playerid, item, itype, sig):
        """ARM 上 Kodi/Emby Gen 界面直接切集时，onAVStarted 重建为干净起播。

        场景：前一段视频还在播（探测到 active video，最近 6s 内有记录），
        现在已经开始播另一个条目 —— 这是界面里点下一集/自动连播，没经过
        插件切集前的停播等待。若不管，约 5s 后会触发 DV 模式二次切换黑屏。
        这里立刻停播、等显示模式回界面、再按原队列位置重开同一集。"""
        if not IS_ARM:
            return False
        now = time.time()
        expected = float(getattr(self, "_arm_expected_av_ts", 0) or 0)
        if now < expected:
            self._arm_expected_av_ts = 0.0
            return False                              # 插件自己刚重建的起播
        prev = getattr(self, "_arm_prev_active", None) or {}
        if prev.get("media") != "video":
            return False
        if not prev.get("sig") or prev.get("sig") == sig:
            return False
        if now - float(prev.get("ts") or 0) > 6.0:
            return False
        # 记录原队列位置；优先按队列位置重开，保留 Emby Gen 队列与自动连播
        plid = None
        qpos = None
        resume_s = 0
        try:
            props = kodi_call("Player.GetProperties", {
                "playerid": playerid,
                "properties": ["position", "playlistid", "time"],
            }) or {}
            plid = props.get("playlistid")
            qpos = props.get("position")
            resume_s = hms_seconds(props.get("time") or {})
        except Exception:                             # noqa: BLE001
            plid = qpos = None
        self._arm_expected_av_ts = now + 12.0
        threading.Thread(
            target=self._arm_repair_direct_switch,
            args=(plid, qpos, resume_s, item, itype),
            daemon=True, name="arm-dv-reopen").start()
        print("[arm] 检测到界面直接切集，停止后重建干净起播（队列 %s/%s）"
              % (plid, qpos))
        return True

    def _arm_repair_direct_switch(self, plid, qpos, resume_s, item, itype):
        """后台：停播等界面模式，再按原队列位置重开刚起的这一集。"""
        try:
            self._arm_stop_wait_gui()
            opened = False
            if plid is not None and qpos is not None:
                try:
                    self._arm_expected_av_ts = time.time() + 12.0
                    kodi_call("Player.Open", {
                        "item": {"playlistid": int(plid), "position": int(qpos)}})
                    opened = True
                except Exception as exc:              # noqa: BLE001
                    print("[warn] ARM 重建队列起播失败: %r" % (exc,),
                          file=sys.stderr)
            if not opened:
                iid = 0
                try:
                    iid = int(item.get("id") or item.get("episodeid")
                              or item.get("movieid") or 0)
                except (TypeError, ValueError):
                    iid = 0
                target = None
                if itype == "episode" and iid > 0:
                    target = {"episodeid": iid}
                elif itype == "movie" and iid > 0:
                    target = {"movieid": iid}
                elif item.get("file"):
                    target = {"file": item.get("file")}
                if target:
                    params = {"item": target}
                    if resume_s > 3:
                        params["options"] = marker_resume_value(int(resume_s))
                    self._arm_expected_av_ts = time.time() + 12.0
                    kodi_call("Player.Open", params)
                    opened = True
            if opened:
                print("[arm] 已重建为从界面起的干净起播")
                threading.Thread(target=self._arm_reveal_when_playing,
                                 args=(10.0,), daemon=True,
                                 name="arm-reveal").start()
                # 队列位置起播不吃 options.resume；若原来是中途切集，补一次定位
                if resume_s > 3 and plid is not None:
                    threading.Thread(target=self._arm_resume_after_open,
                                     args=(resume_s,), daemon=True,
                                     name="arm-dv-resume").start()
            else:
                self._arm_cover(False)
        except Exception as exc:                      # noqa: BLE001
            print("[warn] ARM 重建直接切集失败: %r" % (exc,),
                  file=sys.stderr)
            self._arm_cover(False)

    def _arm_resume_after_open(self, resume_s):
        deadline = time.time() + 6.0
        while time.time() < deadline:
            try:
                pls = kodi_call("Player.GetActivePlayers", {}) or []
            except Exception:                         # noqa: BLE001
                pls = []
            if pls:
                try:
                    kodi_call("Player.Seek", {
                        "playerid": int(pls[0].get("playerid") or 1),
                        "value": {"time": {"hours": resume_s // 3600,
                                           "minutes": (resume_s % 3600) // 60,
                                           "seconds": resume_s % 60,
                                           "milliseconds": 0}},
                    })
                except Exception:                     # noqa: BLE001
                    pass
                return
            time.sleep(0.2)
    def _marker_skip_credits(self, pid, item):
        """片尾到点：优先直接切下一集（队列 → 上下文 → Emby Gen），没有下一集则保持自然播放。"""
        # 1) Kodi 队列里已有下一条（普通列表 / Emby Gen 补进来的后续集都在这里）
        try:
            props = kodi_call("Player.GetProperties", {
                "playerid": pid, "properties": ["position", "playlistid"],
            }) or {}
            qpos = int(props.get("position", -1))
            plid = props.get("playlistid", 1)
            if qpos >= 0:
                q = kodi_call("Playlist.GetItems", {
                    "playlistid": plid, "properties": ["file", "title"],
                }) or {}
                rows = q.get("items") or []
                total = len(rows) or int((q.get("limits") or {}).get("total") or 0)
                if qpos + 1 < total:
                    stopped = self._arm_prepare_switch()
                    nrow = rows[qpos + 1] if qpos + 1 < len(rows) else {}
                    ninfo = self._marker_queue_row_target(nrow) if nrow else None
                    if ninfo and ninfo.get("intro", 0) >= MARKER_MIN_INTRO:
                        try:
                            kodi_call("Player.Open", {
                                "item": ninfo["item"],
                                "options": marker_resume_value(ninfo["intro"])})
                            for r in rows[qpos + 2:]:
                                ti = self._marker_queue_row_item(r)
                                if ti:
                                    kodi_call("Playlist.Add", {
                                        "playlistid": plid, "item": ti})
                            print("[markers] 自动跳过片尾 → 起播前无感播放下一集（%ds）"
                                  % ninfo["intro"])
                            return True
                        except KodiError:
                            pass
                    if stopped:
                        # ARM 上刚停播并等显示模式回界面，此时用 Open 从队列位置起播
                        kodi_call("Player.Open", {
                            "item": {"playlistid": plid, "position": qpos + 1}})
                    else:
                        kodi_call("Player.GoTo", {"playerid": pid, "to": qpos + 1})
                    print("[markers] 自动跳过片尾 → 直接播放下一集（队列 %d/%d）"
                          % (qpos + 2, total))
                    return True
        except Exception as exc:                  # noqa: BLE001
            print("[warn] 跳过片尾读取队列失败: %r" % (exc,), file=sys.stderr)

        # 2) 队列还没补齐：按插件当前上下文切到下一集
        ctx = getattr(self, "_ctx", None)
        if ctx:
            items = ctx.get("items") or []
            try:
                idx = self._ctx_index(ctx, item)
            except Exception:                     # noqa: BLE001
                idx = None
            if idx is None and time.time() - float(ctx.get("last_ts") or 0) < 15:
                idx = ctx.get("last")
            try:
                idx = int(idx) if idx is not None else None
            except (TypeError, ValueError):
                idx = None
            if idx is not None and 0 <= idx < len(items) - 1:
                self._arm_prepare_switch()
                nit = items[idx + 1] or {}
                eid = str(nit.get("emby_id") or "")
                st = getattr(self, "_emby_play", None)
                if eid and st and st.get("gen_sid"):
                    try:
                        nkid = 0
                        nint = 0
                        try:
                            nkid = int(nit.get("kodi_id") or 0)
                        except (TypeError, ValueError):
                            nkid = 0
                        if nkid:
                            nint = marker_intro_for_open(
                                nit.get("file") or "", nit.get("title") or "",
                                season=nit.get("season"), episode=nit.get("episode"),
                                showtitle=nit.get("showtitle") or "")
                        opened_direct = False
                        if nkid and nint >= MARKER_MIN_INTRO:
                            try:
                                kodi_call("Player.Open", {
                                    "item": {"episodeid": nkid},
                                    "options": marker_resume_value(nint)})
                                opened_direct = True
                            except KodiError:
                                opened_direct = False
                        if not opened_direct:
                            emby_client.emby_gen_push(eid, server_id=st.get("gen_sid"))
                        with self.lock:
                            if getattr(self, "_emby_play", None) is st:
                                st["id"] = eid
                            ctx["last"] = idx + 1
                            ctx["last_ts"] = time.time()
                            ctx["cmd_index"] = idx + 1
                            ctx["cmd_ts"] = time.time()
                            ctx["enq_start"] = idx + 1
                            ctx["enq_end"] = idx + 2
                        tok = "%s:%s" % (st.get("psid") or "gen", eid)
                        self._emby_dt = tok
                        threading.Thread(target=self._emby_deftrack,
                                         args=(eid, tok), daemon=True,
                                         name="emby-deftrack").start()
                        threading.Thread(target=self._emby_fill_queue,
                                         args=(items, idx + 1), daemon=True,
                                         name="emby-fillq").start()
                        if opened_direct:
                            print("[markers] 自动跳过片尾 → 起播前无感播放 Emby 下一集（%ds）"
                                  % nint)
                        else:
                            print("[markers] 自动跳过片尾 → Emby Gen 下一集 %s" % eid)
                        return True
                    except Exception as exc:      # noqa: BLE001
                        print("[warn] 跳过片尾推送下一集失败: %r" % (exc,),
                              file=sys.stderr)
                try:
                    if ctx.get("pan_local"):
                        self._pan_start(ctx, idx + 1, "next")
                    else:
                        self.play_context(items, idx + 1,
                                          ctx.get("mode") or "folder",
                                          ctx.get("media") or "video")
                    print("[markers] 自动跳过片尾 → 从上下文直接播放下一集")
                    return True
                except Exception as exc:          # noqa: BLE001
                    print("[warn] 跳过片尾切下一集失败: %r" % (exc,),
                          file=sys.stderr)

        # 3) 当前剧/季最后一集：不跳片尾，让它自己播完、自然结束
        print("[markers] 当前为最后一集，片尾不跳过，自然播放结束")
        return False

    def _marker_tick(self, sig, pid, item, itype, src_name, pos_s, duration_s, speed):
        """4.41：每轮探测维护当前剧集的片头/片尾标记状态与提示。

        - 起播（pos ≤ 15s）且该季没有片头标记 → prompt="intro"
        - 播到距结束 ≤ 180s 且该季没有片尾标记 → prompt="credits"
        - 有标记则自动跳过：片头仅在起播后 20 秒内跳一次；片尾到点跳末尾一次
        返回给前端的字段（不含内部状态）由 self.state["mk"] 下发。"""
        ident = marker_identity(item, itype, src_name)
        if not ident:
            self._marker_reset()
            return None
        show_key, show_name, season, ep = ident
        with self._mk_lock:
            if self._mk_sig != sig:
                self._mk_sig = sig
                self._mk_from_head = pos_s <= MARKER_FROM_HEAD_MAX
                self._mk_dismissed = set()
                self._mk_credits_shown = False
                self._mk_intro_skipped = False
                self._mk_credits_skipped = False
                self._mk_started_at = time.time()
            if self._marker_data is None:
                self._marker_data = markers_load()
            self._mk_pid = pid
            self._mk_item = item
            data = self._marker_data
            show = (data.get("shows") or {}).get(show_key) or {}
            seas = (show.get("seasons") or {}).get(str(season)) or {}
            intro_end = int(seas.get("intro_end") or 0)
            # 4.39：片尾规则 = 距本集结束的剩余秒数（各集时长不同也能对齐片尾）
            credits_lead = int(seas.get("credits_lead") or 0)
            no_prompt = bool(show.get("no_prompt"))
            if no_prompt:
                self._mk_dismissed.update(("intro", "credits"))

            # 自动跳过片头（起播 20 秒内做一次，避免和用户主动快退打架；
            # 正常路径在 onAVStarted / Player.Open resume 已经提前跳过，这里只是兜底）
            if (intro_end > 0 and not self._mk_intro_skipped
                    and duration_s > intro_end and pos_s + 2 < intro_end
                    and time.time() - self._mk_started_at < 20):
                self._mk_intro_skipped = True
                try:
                    kodi_call("Player.Seek", {
                        "playerid": pid,
                        "value": {"time": {"hours": intro_end // 3600,
                                           "minutes": (intro_end % 3600) // 60,
                                           "seconds": intro_end % 60,
                                           "milliseconds": 0}},
                    })
                    print("[markers] 自动跳过片头 → %ds（%s S%d）"
                          % (intro_end, show_name, season))
                    pos_s = intro_end
                except Exception as exc:          # noqa: BLE001
                    print("[warn] 自动跳过片头失败: %r" % (exc,), file=sys.stderr)

            # 自动跳过片尾：本集剩余时间 ≤ 已标记的剩余秒数即到片尾
            # （有下一集直接切下一集；最后一集不跳过）。本集总时长 ≤ 剩余秒数
            # （异常短片 / 时长还没读到）时不跳，避免一开播就切走整集。
            if (credits_lead > 0 and not self._mk_credits_skipped
                    and duration_s > credits_lead
                    and pos_s < duration_s
                    and (duration_s - pos_s) <= credits_lead
                    and speed
                    and time.time() - self._mk_started_at >= MARKER_CREDIT_GRACE):
                self._mk_credits_skipped = True
                print("[markers] 到片尾（本集剩余 %ds ≤ 标记剩余 %ds）"
                      % (max(0, int(duration_s - pos_s)), credits_lead))
                if self._marker_skip_credits(pid, item):
                    pos_s = max(0, duration_s - 1)

            prompt = ""
            if not no_prompt:
                if "intro" not in self._mk_dismissed and pos_s > MARKER_INTRO_PROMPT_MAX:
                    self._mk_dismissed.add("intro")
                if (not credits_lead and duration_s > 0
                        and pos_s < duration_s
                        and (duration_s - pos_s) <= MARKER_CREDITS_LEAD):
                    self._mk_credits_shown = True
                if (self._mk_credits_shown and not credits_lead
                        and "credits" not in self._mk_dismissed):
                    prompt = "credits"
                elif (not intro_end and self._mk_from_head
                        and "intro" not in self._mk_dismissed):
                    prompt = "intro"
            mk = {
                "key": show_key, "show": show_name,
                "season": season, "ep": ep,
                "intro_end": intro_end or None,
                "credits_lead": credits_lead or None,
                "no_prompt": no_prompt, "prompt": prompt,
                "pos": int(pos_s), "dur": int(duration_s),
            }
            self._mk_cur = mk
            return dict(mk)

    def _marker_position(self, mk):
        """向 Kodi 取当前实时播放位置/时长（取不到退回最近一次探测值）。"""
        pos = dur = None
        try:
            players = kodi_call("Player.GetActivePlayers") or []
            if players:
                pid = players[0].get("playerid", 1)
                props = kodi_call("Player.GetProperties", {
                    "playerid": pid,
                    "properties": ["time", "totaltime"],
                }) or {}
                if isinstance(props.get("time"), dict):
                    pos = hms_seconds(props.get("time"))
                if isinstance(props.get("totaltime"), dict):
                    dur = hms_seconds(props.get("totaltime"))
        except Exception:                         # noqa: BLE001
            pos = dur = None
        if pos is None:
            pos = int(mk.get("pos") or 0)
        if not dur:
            dur = int(mk.get("dur") or 0)
        return int(pos), int(dur)

    def marker_action(self, action, payload=None):
        """4.41：控制接口的片头/片尾标记动作。

        action:
          mark         - 用当前播放位置记为本季的片头结束 / 片尾开始
          mark_never   - 该剧不再弹片头、片尾提示（跨季生效）
          mark_dismiss - 本次播放先关闭这一条提示（不落盘）
          mark_menu_open - 打开设置面板期间先压住本次自动提示（不落盘）
          mark_clear   - 清除本季片头/片尾标记（kind: intro/credits/all），写删除墓碑
          mark_restore_prompt - 恢复该剧的片头片尾提示（no_prompt=False）
        """
        payload = payload or {}
        with self._mk_lock:
            mk = self._mk_cur
            if not mk:
                return {"ok": False, "error": "当前没有正在播放的剧集"}
            kind = str(payload.get("kind") or mk.get("prompt") or "").strip()
            if action == "mark_menu_open":
                self._mk_dismissed.update(("intro", "credits"))
                mk["prompt"] = ""
                return {"ok": True, "action": action, "mk": dict(mk)}
            if action == "mark_dismiss":
                if kind in ("intro", "credits"):
                    self._mk_dismissed.add(kind)
                mk["prompt"] = ""
                return {"ok": True, "action": action, "kind": kind, "mk": dict(mk)}
            if self._marker_data is None:
                self._marker_data = markers_load()
            data = self._marker_data
            shows = data.setdefault("shows", {})
            show = shows.setdefault(mk["key"], {"name": mk.get("show") or "",
                                                "seasons": {}})
            show["name"] = mk.get("show") or show.get("name") or ""
            if action == "mark_never":
                _marker_apply_prompt(show, True)
                markers_save(data)
                marks_sync_kick()
                self._mk_dismissed.update(("intro", "credits"))
                mk["no_prompt"] = True
                mk["prompt"] = ""
                return {"ok": True, "action": action, "mk": dict(mk)}
            if action == "mark_restore_prompt":
                _marker_apply_prompt(show, False)
                markers_save(data)
                marks_sync_kick()
                self._mk_dismissed.clear()
                mk["no_prompt"] = False
                mk["prompt"] = ""
                return {"ok": True, "action": action, "mk": dict(mk)}
            if action == "mark_clear":
                seasons = show.setdefault("seasons", {})
                srec = seasons.setdefault(str(mk["season"]), {})
                if kind in ("intro", "credits"):
                    targets = ["intro_end" if kind == "intro" else "credits_lead"]
                elif kind in ("all", "season", "both", ""):
                    targets = list(MARKER_FIELDS)
                else:
                    return {"ok": False, "error": "未知标记类型"}
                for f in targets:
                    _marker_apply_field(srec, f, 0)
                    if f == "intro_end":
                        mk["intro_end"] = None
                        self._mk_intro_skipped = True
                        self._mk_dismissed.add("intro")
                    else:
                        mk["credits_lead"] = None
                        self._mk_credits_skipped = True
                        self._mk_dismissed.add("credits")
                mk["prompt"] = ""
                markers_save(data)
                marks_sync_kick()
                return {"ok": True, "action": action, "kind": kind, "mk": dict(mk)}
            if action != "mark":
                return {"ok": False, "error": "未知操作"}
            if kind not in ("intro", "credits"):
                return {"ok": False, "error": "当前没有待标记的提示"}
            pos, dur = self._marker_position(mk)
            seasons = show.setdefault("seasons", {})
            srec = seasons.setdefault(str(mk["season"]), {})
            lead = 0
            first_credits_mark = False
            if kind == "intro":
                if pos < MARKER_MIN_INTRO:
                    return {"ok": False,
                            "error": "片头还没播完，请看到正片开始再点确定"}
                _marker_apply_field(srec, "intro_end", int(pos))
                mk["intro_end"] = int(pos)
                self._mk_intro_skipped = True     # 刚标记完，本次别立刻再跳
            else:
                # 4.39：片尾记录「距本集结束剩余秒数」，不再记录绝对播放位置
                if dur <= 0:
                    return {"ok": False,
                            "error": "还没读到本集总时长，请稍后再标记"}
                if pos >= dur:
                    return {"ok": False, "error": "已到片尾末尾，请重播后再标记"}
                lead = int(dur - pos)
                if lead <= 0:
                    return {"ok": False, "error": "已到片尾末尾，请重播后再标记"}
                first_credits_mark = int(srec.get("credits_lead") or 0) <= 0
                _marker_apply_field(srec, "credits_lead", lead)
                mk["credits_lead"] = lead
                self._mk_credits_skipped = True
            markers_save(data)
            marks_sync_kick()
            self._mk_dismissed.add(kind)
            mk["prompt"] = ""
            out = {"ok": True, "action": action, "kind": kind,
                   "position": int(pos), "mk": dict(mk)}
            if lead:
                out["lead"] = lead
            if first_credits_mark:
                # 4.39：首次标记片尾后不用再按遥控，2 秒后自动播放下一集
                out["auto_next_in"] = MARKER_AUTO_NEXT_DELAY
                self._marker_schedule_auto_next(
                    getattr(self, "_mk_sig", "") or "", dict(mk),
                    getattr(self, "_mk_pid", 0) or 0,
                    getattr(self, "_mk_item", None) or {})
            return out

    def _probe(self):
        players = kodi_call("Player.GetActivePlayers") or []
        if not players:
            self._emby_tick(None, None)        # 3.46：播放器空了 → 结束上报
            self._marker_reset()
            return dict(PLAYER_IDLE)

        p = players[0]
        pid = p.get("playerid", 0)
        ptype = p.get("type", "")          # audio / video / picture
        if ptype == "picture":
            self._emby_tick(None, None)
            return dict(PLAYER_IDLE)

        item = {}
        try:
            res = kodi_call("Player.GetItem", {
                "playerid": pid,
                "properties": kodi_list_fields(),
            }) or {}
            item = res.get("item", {}) or {}
        except KodiError:
            pass

        # 设备端接管（3.43）：Kodi 界面直接播 115 挂载文件、不经本插件时，
        # 后台把所在文件夹补进 Kodi 队列（音频自动接下一首 / 视频不再原地循环）
        self._maybe_dev_takeover(item)

        props = {}
        try:
            props = kodi_call("Player.GetProperties", {
                "playerid": pid,
                "properties": ["speed", "position", "time", "totaltime",
                               "percentage", "playlistid",
                               # 音轨/字幕的当前下标：前端两个选择框靠它跟播放器同步
                               "currentaudiostream", "currentsubtitle",
                               "subtitleenabled"],
            }) or {}
        except KodiError:
            pass

        # 3.46：Emby 推送播放的进度上报（每轮轮询都过一眼）
        self._emby_tick(item, props)

        # 4.21：默认音轨/字幕 —— 115/本地/文件夹/原生起播（Emby 已在 emby_play_begin 处理）
        if item:
            self._maybe_deftrack(item, pid, ptype)

        # 队列信息：决定"上一集/下一集"是否可用
        qid = props.get("playlistid", -1)
        qpos = props.get("position", 0)
        # 窗口长度必须和 qsize 按**同一时刻**比：先记下此刻的窗口，再去读队列长度。
        # 3.41 的后台补队列线程每加一条就把窗口推一格，拿「早先读的 qsize」比
        # 「此刻的窗口」必然偏小，会误判成队列被改过而把窗口清零（CoreELEC 盒子实测：
        # 补队列的几秒里 pos 在 25 / -1 之间闪烁）。
        snap_ctx = self._ctx
        snap_win = (int((snap_ctx or {}).get("enq_end") or 0)
                    - int((snap_ctx or {}).get("enq_start") or 0))
        qsize = 0
        try:
            pl = kodi_call("Playlist.GetItems", {
                "playlistid": qid, "limits": {"start": 0, "end": 0},
            }) or {}
            qsize = pl.get("limits", {}).get("total", 0)
        except KodiError:
            qsize = 0

        itype = item.get("type") or ("song" if ptype == "audio" else "movie")
        # 插件/直链播放常把 type 给成 unknown：按播放器类型归一，否则片名、
        # 歌手、频谱等"按类型分支"的逻辑全部走不到
        if itype == "unknown" or itype not in KIND_LABEL:
            itype = "song" if ptype == "audio" else "movie"
        # 115 本地登录：Kodi 只拿得到直链里的文件名（m3u8 甚至是 pickcode.m3u8），
        # 片名、季集判定都得改用起播时记下的真实文件名，否则页面/列表显示一串 id。
        pan_name = self._pan_name_of(item)
        src_name = pan_name or item.get("file") or item.get("path") or ""
        # 文件名带季集标识（第1季第2集 / S01季E02集 / S1E1 / S01E01 …）时，
        # 优先判定为剧集而不是电影：插件源、115 巨库这些没有媒体库信息的条目
        # 常把剧集报成 movie 或 unknown，按电影走就会拿错标题、找错海报。
        ep_from_name = False
        if itype in ("movie", "episode") and ptype != "audio" and \
                looks_like_episode(src_name):
            ep_from_name = itype != "episode"
            itype = "episode"

        # 4.11：DSD（.dsf / .dff / .dsd）。本地文件 Kodi 多半交给音乐播放器；但经插件、
        # 直链这类入口起播时也可能落到视频播放器 —— Kodi 就把它报成 movie：页面既没有
        # 媒体信息（走了视频分支，读不到采样率），也不出音量控件（音量只在音频时才有）。
        # 只要文件名或当前音频流认得出是 DSD，就一律按音乐处理，音量控件随之可用。
        dsd_name = src_name if is_dsd_item(src_name, props.get("currentaudiostream")) else ""
        if dsd_name and itype != "song":
            itype = "song"

        detail = ""

        # ---- 规格徽标 / 影片元数据 / 下方列表（仅电影与剧集） ----
        res_label = hdr = ch = ""
        meta = None
        plot = ""
        listing = None

        if itype in ("movie", "episode"):
            # 插件（如 Emby）来源的条目经常只给标题和海报，缺 plot / streamdetails，
            # 这时回查媒体库补齐；结果按 id 缓存 2 分钟，避免 1Hz 轮询反复查询
            if not item.get("streamdetails") or not item.get("plot"):
                item = self._enrich(itype, item)
            res_label, hdr, ch = stream_specs(item)
            if itype == "movie":
                meta = movie_meta(item)
            plot = (item.get("plot") or item.get("plotoutline") or "").strip()
        else:
            # 未刮削的散装文件（文件夹播放最常见）：没有库信息，但简介往往还在
            plot = (item.get("plot") or item.get("plotoutline") or "").strip()

        # 4.7：副标题后面的媒体信息（实时信息标签，不分片源；放在 _enrich 后面，
        # 实时标签还没出时可以顺手借库里的 streamdetails 兜底）；播音频时再问一次音量
        try:
            mi = media_info(ptype, item, props, dsd=dsd_name)
        except Exception:                             # noqa: BLE001  读不到就不显示
            mi = {}
        volume = app_volume() if (ptype == "audio" or itype == "song") else None

        # 片名与年份在媒体库补全之后再算：补全可能带来真实片名与年份。
        # display_title / display_year 同时兼容占位标题和多种年份写法。
        title = display_title(item)
        subtitle = ""
        if itype == "episode":
            show = (item.get("showtitle") or "").strip()
            season = field_int(item.get("season"))
            ep = field_int(item.get("episode"))
            se = ""
            # Kodi 对插件源 / 115 直链常把 season/episode 报成 -1（未刮削），
            # 直接 %02d 会拼出「S-1E-1」。只有正数才采信 Kodi，否则回落到文件名。
            if season is not None and season > 0 and ep is not None and ep > 0:
                se = "S%02dE%02d" % (season, ep)
            else:
                ns, ne = ep_mark_season_episode(src_name)
                if ns and ne:
                    se = "S%02dE%02d" % (ns, ne)
            # 插件源常把 showtitle 填成整条文件名，与片名重复，别在副标题再念一遍
            raw_file = source_basename(src_name)
            stem = raw_file.rsplit(".", 1)[0] if raw_file else ""
            if show and (show == title or show == raw_file or (stem and show == stem)):
                show = ""
            if not title or title == "未知内容":
                title = show or "未知剧集"
            subtitle = " · ".join([x for x in (se, show) if x])
            if not subtitle and ep_from_name:
                # 仅凭文件名判成剧集、又拿不到季集号与剧名时，副标题按原来的
                # 电影口径补年份，免得改判定后片名下面反而空了。
                year = display_year(item)
                subtitle = ("%s 年" % year) if year else ""
        elif itype == "song":
            # 音乐文件的 title 来自 ID3/FLAC 标签，常与文件名不符（甚至整个仓库共用
            # 一个标签标题）；按需求统一显示实际文件名。
            fname = source_basename(src_name)
            cut = fname.rfind(".")
            if cut > 0:
                fname = fname[:cut]
            if fname.strip():
                title = fname.strip()
            # 音频文件不显示副标题（用户 2026-12-07）：歌手 / 专辑不再上屏，
            # 片名下面整行收起；标签值连参考价值一起去掉，免得页面各处口径不一。
        elif itype == "movie":
            year = display_year(item)
            subtitle = ("%s 年" % year) if year else ""

        # 115 本地登录：片名以起播时记下的真实文件名为准。
        # Kodi 对 file= 直链只把 URL 里的文件名当 label，m3u8 更是 pickcode.m3u8，
        # 不纠正就会显示成「<pickcode>」这种乱码似的 id（3.34 修）。
        fixed = pan_title_of(item, pan_name)
        if fixed:
            title = fixed

        # 列表：优先用本进程记下的播放上下文 —— 任何入口起播都带整条列表，
        # 且每一项的 pos 与 Kodi 队列一一对应。没有上下文时退回媒体库剧集 /
        # 当前目录，行为与以前一致。
        lib_list = self._unplayed_eps(qid, qpos, item) if itype == "episode" else None
        ctx = self._ctx
        if ctx and time.time() - float(ctx.get("ts") or 0) > 43200:
            ctx = None                      # 上下文超过 12 小时作废
        ctx_idx = self._ctx_index(ctx, item) if ctx else None
        if ctx and time.time() - float(ctx.get("cmd_ts") or 0) < 3.0:
            ctx_idx = ctx.get("cmd_index", ctx_idx)
        if ctx_idx is not None:
            ctx["last"] = ctx_idx
            ctx["last_ts"] = time.time()
            # 队列被外部改过（换过片单/清过队列）时 pos 不再可信，点击时按需重建。
            # 115 本地登录的列表单条起播时落在哪个队列以 Kodi 实际为准（_pan_fill 记的 plid）。
            # （队列里只有窗口 [enq_start, enq_end) 这一段，所以比的是窗口长度）
            want_plid = ctx.get("plid") or (0 if ctx.get("media") == "audio" else 1)
            # 探测期间上下文被换掉（有新的起播）时长度比不出名堂，这一轮不按长度判。
            win = snap_win if ctx is snap_ctx else None
            if qid != want_plid or (win is not None and qsize < win):
                ctx = dict(ctx, enq_start=0, enq_end=0)
            listing = self._ctx_listing(ctx, ctx_idx)
        if not listing:
            listing = lib_list
        if not listing:
            listing = self._folder_list(item, qid, qpos, qsize)

        rating = None
        try:
            if item.get("rating"):
                rating = round(float(item["rating"]), 1)
        except (TypeError, ValueError):
            rating = None

        # 海报：音乐用内置通用封面；剧集只用剧集主海报，跳过单集剧照；
        # 电影沿用原有 poster/thumb/cover/thumbnail 顺序，不改动。
        poster_key = ""
        poster_missing = False
        art = item.get("art") or {}
        if itype == "song":
            has_art = bool(art.get("thumb") or art.get("cover") or item.get("thumbnail"))
            poster_key = "music"
            poster_missing = not has_art          # 内置封面遮着，但可以找真实封面
        else:
            cand = self._art_poster_cand(item, itype)
            got = self.fetch_image(cand)
            if got:
                poster_key = got[0]
            poster_missing = not poster_key

        # 缺海报：只准备候选给用户挑，任何文件都不写，等 /api/poster/apply 确认
        sig = self._sig(item, itype)
        self._last_sig = sig
        override = self._override_key(sig)
        if not override and ep_from_name:
            # 兼容：同一条目以前按电影判定时下载过的海报，签名里带的是 movie，
            # 这里回查一次旧的签名，免得改判定后用户下的海报突然不见了。
            override = self._override_key(self._sig(item, "movie"))
        if override:
            poster_key = override
            poster_missing = False
            self.proposal = None
            self._prev_proposal = None
        else:
            # 自己没有海报时，剧集可以借用「同文件夹里用户下载过的那张」：
            # 前提三条全满足 —— 本条判定为剧集、本条原本没海报、那张是用户
            # 点「找海报」下载的。电影不查文件夹索引，永远借不到。
            if poster_missing and itype == "episode":
                fkey = self._folder_override_key(
                    itype, poster_folder(item.get("file") or item.get("path") or ""))
                if fkey:
                    poster_key = fkey
                    poster_missing = False
            force = False
            if self._force_next:
                self._force_next = False
                force = True
            if (poster_missing or force) and ptype != "audio":
                self._build_offer(sig, item, itype, title, subtitle,
                                  item.get("file") or "", art, force=force)
            elif self.proposal and self.proposal.get("sig") != sig:
                self.proposal = None
                if self._prev_proposal and self._prev_proposal.get("sig") != sig:
                    self._prev_proposal = None

        speed = props.get("speed", 0) or 0
        pct = props.get("percentage", 0) or 0
        pos_s = duration_s = 0
        try:
            t = props.get("time") or {}
            pos_s = int(t.get("hours", 0)) * 3600 + int(t.get("minutes", 0)) * 60 + int(t.get("seconds", 0))
            tt = props.get("totaltime") or {}
            duration_s = int(tt.get("hours", 0)) * 3600 + int(tt.get("minutes", 0)) * 60 + int(tt.get("seconds", 0))
        except (TypeError, ValueError):
            pass

        media = "audio" if (ptype == "audio" or itype == "song") else "video"
        # ARM 直接切集守卫用：记录最近一次探测到的在播视频条目与时间
        self._arm_prev_active = {"sig": sig, "ts": time.time(), "media": media}

        # 上一集/下一集：有上下文就按列表顺序判断（和右侧列表、队列完全一致），
        # 否则沿用 Kodi 队列位置。
        if ctx_idx is not None and ctx:
            has_prev = ctx_idx > 0
            has_next = ctx_idx < len(ctx["items"]) - 1
        else:
            has_prev = qpos > 0
            has_next = (qsize > 0 and qpos < qsize - 1)

        # 剧集计数（待看/共 N 集/共 N 季）仍以媒体库为准，但只在条目数一致时
        # 采用，避免上下文列表与媒体库列表不同步时给出错误的"共 N 集"。
        ep_total = (listing or {}).get("total", 0)
        ep_unplayed = (listing or {}).get("unplayed", 0)
        ep_seasons = (listing or {}).get("seasons", 0)
        if ctx_idx is not None and lib_list and \
                len(lib_list.get("items") or []) == len((listing or {}).get("items") or []):
            ep_total = lib_list.get("total") or ep_total
            ep_unplayed = lib_list.get("unplayed", ep_unplayed)
            ep_seasons = lib_list.get("seasons", ep_seasons)

        # 当前音轨/字幕下标：Kodi 在电视遥控器上换轨时，这两个值会跟着变，
        # 页面两个选择框每轮轮询都按它回正
        cur_a = props.get("currentaudiostream") or {}
        cur_s = props.get("currentsubtitle") or {}
        try:
            aidx = int(cur_a.get("index"))
        except (TypeError, ValueError):
            aidx = None
        try:
            sidx = int(cur_s.get("index"))
        except (TypeError, ValueError):
            sidx = None

        # 4.41：片头/片尾标记状态 + 提示（非剧集返回 None）
        mk = None
        try:
            mk = self._marker_tick(sig, pid, item, itype, src_name,
                                   pos_s, duration_s, speed)
        except Exception as exc:                  # noqa: BLE001
            print("[warn] 片头片尾标记处理失败: %r" % (exc,), file=sys.stderr)

        return {
            "active": True, "kodi": True,
            "kind": itype, "kind_label": KIND_LABEL.get(itype, "媒体"),
            "media": media,
            "title": title, "subtitle": subtitle, "detail": detail,
            "paused": (speed == 0),
            "position": pos_s, "duration": duration_s,
            "progress": round(max(0.0, min(100.0, float(pct))), 1),
            "mk": mk,
            "poster_key": poster_key,
            "poster_missing": bool(poster_missing),
            "poster_token": (self.proposal or {}).get("token", "") if poster_missing else "",
            "poster_cand_count": len((self.proposal or {}).get("cands") or []) if poster_missing else 0,
            "poster_busy": bool((self.proposal or {}).get("busy")) and poster_missing,
            "has_prev": has_prev,
            "has_next": has_next,
            "queue_pos": qpos + 1 if qsize else 0,
            "queue_size": qsize,
            # 音轨 / 字幕
            "aidx": aidx, "sidx": sidx,
            "sub_on": bool(props.get("subtitleenabled")),
            "track_key": sig or "",
            # 规格徽标
            "rating": rating, "hdr": hdr, "res": res_label, "channels": ch,
            # 4.7：媒体信息（见 media_info）与音量（只有音频播放器才有）
            "mi": mi, "volume": volume,
            # 简介（完整，不截断）；下方列表：剧集=待看，文件夹=视频/音频
            "meta": meta, "plot": plot,
            "list_mode": (listing or {}).get("mode", ""),
            "eps": (listing or {}).get("items", []),
            "ep_total": ep_total,
            "ep_unplayed": ep_unplayed,
            "ep_seasons": ep_seasons,
        }

    # ---------------- 媒体库补全 ----------------
    def _enrich(self, itype, item):
        """用媒体库接口补齐 Player.GetItem 缺失的 plot / streamdetails。"""
        iid = item.get("id") or item.get("movieid") or item.get("episodeid")
        try:
            iid = int(iid)
        except (TypeError, ValueError):
            return item
        if iid <= 0:
            return item

        key = (itype, iid)
        now = time.time()
        with self.lock:
            hit = self._detail_cache.get(key)
        if hit and now - hit[0] < 120:
            det = hit[1]
        else:
            det = {}
            try:
                if itype == "movie":
                    r = kodi_call("VideoLibrary.GetMovieDetails", {
                        "movieid": iid, "properties": DETAIL_FIELDS,
                    }) or {}
                    det = r.get("moviedetails") or {}
                else:
                    r = kodi_call("VideoLibrary.GetEpisodeDetails", {
                        "episodeid": iid, "properties": DETAIL_FIELDS,
                    }) or {}
                    det = r.get("episodedetails") or {}
            except (KodiError, ValueError):
                det = {}
            with self.lock:
                self._detail_cache[key] = (now, det)
                while len(self._detail_cache) > 12:
                    self._detail_cache.pop(next(iter(self._detail_cache)))

        if not det:
            return item
        merged = dict(item)
        for k, v in det.items():
            if not merged.get(k) and v not in (None, "", [], {}, 0):
                merged[k] = v
        return merged

    # ---------------- 剧集列表 ----------------
    def _unplayed_eps(self, qid, cur, item=None):
        """该剧的真实剧集列表：以媒体库为准，播放队列只用于定位播放位置。

        当前播放队列可能只是整部剧的一段（例如从中间续播），拿队列长度当
        总集数会截断列表，也拿不到库里的真实播放记录。媒体库按 tvshowid
        分页读全，队列按文件/季集映射出 Player.GoTo 下标；不在队列里的
        剧集保留 file，点击时用 Player.Open 打开。
        """
        if qid is None or qid < 0:
            return None
        item = item or {}
        tvshowid = field_int(rpc_field(item, "tvshowid")) or 0
        cur_id = field_int(item.get("id") or item.get("episodeid"))
        cur_file = norm_path(item.get("file") or "")
        cur_se = (field_int(item.get("season")), field_int(item.get("episode")))

        sig = (qid, cur, tvshowid, cur_id)
        now = time.time()
        with self.lock:
            cache = self._ep_cache
        if cache and cache[0] == sig and now - cache[1] < 6:
            return cache[2]

        data = None
        if tvshowid > 0:
            try:
                rows, total = kodi_all("VideoLibrary.GetEpisodes", {
                    "tvshowid": tvshowid,
                    "properties": ["title", "season", "episode", "playcount",
                                   "lastplayed", "file"],
                    "sort": {"method": "episode", "order": "ascending"},
                }, "episodes")
            except (KodiError, ValueError, OSError):
                rows, total = [], 0
            # 4.4：列表顺序不依赖 Kodi 的返回顺序。从 Kodi 自己的界面点海报起播时，
            # 主界面列表就是这里的顺序 —— 媒体库的入库顺序不等于集号顺序（ARM 盒实测：
            # 《尚公主》《伟大的长征》返回 E35、E27、E1、E22…），不排就是乱的。
            # sort 参数与语控 _lib_eps 同款；下面再按季、集稳定排一次兜底。
            rows.sort(key=ep_order_key)
            if rows:
                # 队列位置映射：优先文件精确匹配，其次季/集号
                try:
                    qrows, _ = kodi_all("Playlist.GetItems", {
                        "playlistid": qid,
                        "properties": ["file", "season", "episode"],
                    }, "items")
                except (KodiError, ValueError, OSError):
                    qrows = []
                pos_file, pos_se = {}, {}
                for i, q in enumerate(qrows):
                    f = str(q.get("file") or "").strip()
                    if f:
                        pos_file.setdefault(f, i)
                    s, e = field_int(q.get("season")), field_int(q.get("episode"))
                    if s is not None and e is not None:
                        pos_se.setdefault((s, e), i)

                eps, unplayed = [], 0
                for i, it in enumerate(rows):
                    if not isinstance(it, dict):
                        continue
                    watched = item_watched(it)
                    if not watched:
                        unplayed += 1
                    f = norm_path(it.get("file") or "")
                    s, e = field_int(it.get("season")), field_int(it.get("episode"))
                    # 未刮削的插件/直链条目 season/episode 是 -1，别显示成 S-1E-1
                    se = "S%02dE%02d" % (s, e) if s and e and s > 0 and e > 0 else ""
                    eid = field_int(it.get("episodeid"))
                    is_cur = ((cur_id is not None and eid is not None and eid == cur_id) or
                              (bool(cur_file) and f == cur_file) or
                              (all(x is not None for x in cur_se) and (s, e) == cur_se))
                    pos = pos_file.get(f, -1)
                    if pos < 0 and s is not None and e is not None:
                        pos = pos_se.get((s, e), -1)
                    eps.append({
                        "se": se,
                        # 媒体库条目也可能是插件源来的，标题同样要先过可用性判定
                        "title": pretty_name(f, rpc_field(it, "title") or
                                             rpc_field(it, "label") or ""),
                        "cur": is_cur, "watched": watched,
                        "pos": pos, "file": f,
                    })
                if eps:
                    data = {"mode": "episode", "items": eps,
                            "total": max(int(total or 0), len(eps)),
                            "unplayed": unplayed,
                            "seasons": library_season_count(tvshowid, rows)}

        if data is None:
            # 兜底：媒体库不可用（未刮削/插件源）时仍按当前队列展示，
            # 但分页读全，不再依赖单次 limits 造成截断。
            try:
                rows, total = kodi_all("Playlist.GetItems", {
                    "playlistid": qid,
                    "properties": ["title", "file", "season", "episode",
                                   "playcount", "lastplayed"],
                }, "items")
            except (KodiError, ValueError, OSError):
                return None
            eps, unplayed = [], 0
            for i, it in enumerate(rows):
                if (it.get("type") or "episode") != "episode":
                    continue
                watched = item_watched(it)
                if not watched:
                    unplayed += 1
                s, e = field_int(it.get("season")), field_int(it.get("episode"))
                se = "S%02dE%02d" % (s, e) if s and e and s > 0 and e > 0 else ""
                f = norm_path(it.get("file") or "")
                eps.append({"se": se, "title": pretty_name(f, it.get("title") or ""),
                            "cur": i == cur, "watched": watched,
                            "pos": i, "file": f})
            if not eps:
                return None
            data = {"mode": "episode", "items": eps,
                    "total": max(int(total or 0), len(eps)), "unplayed": unplayed,
                    "seasons": library_season_count(0, rows)}

        with self.lock:
            self._ep_cache = (sig, now, data)
        return data

    # ---------------- 文件夹播放的文件列表 ----------------
    def _folder_list(self, item, qid, qpos, qsize):
        """文件夹播放时下方的列表。

        优先读当前文件所在目录（Files.GetDirectory）——这才是"文件夹里有什么"；
        插件/网络源没有真实目录时，退化为整条播放队列。
        两条路径都只保留视频与音频文件，nfo/srt/jpg/zip/exe 等一律过滤。
        """
        cur_file = norm_path(item.get("file") or "")
        folder = ""
        if cur_file and "://" not in cur_file:
            folder = posixpath.dirname(cur_file)
        if not folder and qsize < 2:
            return None

        key = (folder, cur_file, qid, qsize)
        now = time.time()
        with self.lock:
            hit = self._dir_cache.get(key)
        if hit and now - hit[0] < 30:
            return hit[1]

        data = None
        if folder:
            data = self._list_from_folder(folder, cur_file)
            # 单文件播放且目录里只有它自己时不必占地方；文件夹播放则即使只有
            # 一个符合条件的文件也要如实显示，不能悄悄隐藏。
            if data and qsize < 2 and data.get("total", 0) < 2:
                data = None
        if not data and qsize and qsize >= 2:
            data = self._list_from_queue(qid, qpos)

        with self.lock:
            self._dir_cache[key] = (now, data)
            while len(self._dir_cache) > 6:
                self._dir_cache.pop(next(iter(self._dir_cache)))
        return data

    def _list_from_folder(self, folder, cur_file):
        """分页读全当前目录，只保留视频/音频；当前播放项按媒体语义保留。"""
        try:
            rows, _ = kodi_all("Files.GetDirectory", {
                "directory": folder,
                "media": "files",
                "properties": ["file", "title"],
            }, "files")
        except (KodiError, ValueError, OSError):
            return None

        keep = []
        for r in rows:
            f = norm_path(r.get("file") or "")
            if not f or f.endswith("/"):
                continue
            if is_media_path(f) or f == cur_file:
                keep.append(r)
        if not keep:
            return None
        # Files.GetDirectory 给的是文件系统顺序（磁盘上怎么排就怎么给），
        # 目录列表必须按文件名自然序显示，否则编号 01/02… 与内容对不上。
        keep.sort(key=lambda r: natural_key(posixpath.basename(norm_path(r.get("file") or ""))))

        items = []
        cur_base = posixpath.basename(cur_file)
        for i, r in enumerate(keep):
            f = norm_path(r.get("file") or "")
            items.append({
                "se": "%02d" % (i + 1),
                "title": pretty_name(f, r.get("title") or ""),
                # Windows 上同一文件可能一边反斜杠一边正斜杠，归一后再比
                "cur": (f == cur_file) or (posixpath.basename(f) == cur_base),
                "watched": False,
                "pos": -1, "file": f,
            })
        return {"mode": "folder", "items": items,
                "total": len(keep), "unplayed": 0}

    def _list_from_queue(self, qid, qpos):
        """队列兜底：插件/网络源没有真实目录时，分页读全并只保留媒体。"""
        try:
            rows, total = kodi_all("Playlist.GetItems", {
                "playlistid": qid,
                "properties": ["title", "file", "season", "episode", "playcount", "lastplayed"],
            }, "items")
        except (KodiError, ValueError, OSError):
            return None

        items = []
        for i, it in enumerate(rows):
            f = it.get("file") or ""
            if f.endswith("/"):
                continue                    # 目录条目
            t = (it.get("type") or "").lower()
            # Kodi 明确识别为媒体，或扩展名属于视频/音频时才展示。
            if t not in MEDIA_TYPES and not is_media_path(f):
                continue
            s, e = field_int(it.get("season")), field_int(it.get("episode"))
            se = "S%02dE%02d" % (s, e) if s and e and s > 0 and e > 0 else ""
            if not se:
                se = "%02d" % (i + 1)
            watched = item_watched(it)
            items.append({
                "se": se,
                "title": pretty_name(f, it.get("title") or it.get("label") or ""),
                "cur": i == qpos,
                "watched": watched,
                "pos": i, "file": f,
            })
        if not items:
            return None
        return {"mode": "folder", "items": items,
                "total": len(items), "unplayed": 0}

    def _run(self):
        last_good = None
        while not self._stop:
            try:
                st = self._probe()
                last_good = st
            except Exception:
                # Kodi 暂时不可达：保留上一次状态，只标记离线
                st = dict(last_good or PLAYER_IDLE)
                st["kodi"] = False
            with self.lock:
                self.state = st
            time.sleep(1.0)

    # ---------------- 播放上下文：整条列表 + 顺序播放 ----------------
    def _norm_items(self, raw):
        """把前端/网盘给的列表项归一成内部结构。

        115 的条目只有 file_id（起播要现场解析直链），本地/媒体库只有文件路径；
        两种都收，后面 _item_target 统一转成 Kodi 可播放地址。
        """
        out = []
        for it in raw or []:
            if not isinstance(it, dict):
                continue
            f = norm_path(it.get("file") or "")
            fid = str(it.get("fid") or "").strip() or juku_file_id(f)
            eid = str(it.get("emby_id") or "").strip()
            try:
                kid = int(it.get("kodi_id") or 0)
            except (TypeError, ValueError):
                kid = 0
            if not f and not fid and not eid and not kid:
                continue
            out.append({
                "file": f, "fid": fid,
                "title": str(it.get("title") or "").strip(),
                "se": str(it.get("se") or ""),
                "season": it.get("season"),
                "episode": it.get("episode"),
                "showtitle": str(it.get("showtitle") or "").strip(),
                "emby_id": eid,
                "kodi_id": kid,
                "watched": bool(it.get("watched")),
                # 3.41：115 条目的本地挂载路径要跟着走（重建队列 / 点行都靠它）
                "local": str(it.get("local") or "").strip() or (
                    pan_path_local(f) or pan_local_of(fid)) if fid else "",
            })
        return out

    @staticmethod
    def _item_target(it):
        """列表项 -> 可播放地址：巨库走插件动作现场解析，本地登录走占位 token。"""
        fid = (it.get("fid") or "").strip()
        if not fid:
            return norm_path(it.get("file") or "")
        src = norm_path(it.get("file") or "")
        plain = src.split("?")[0].split("#")[0]          # 直链去掉参数再取扩展名
        name = it.get("title") or posixpath.basename(plain)
        # 列表标题可能已被去扩展名（本地/队列条目），插件要靠扩展名判音视频，补回去
        if name and not file_ext(name):
            ext = file_ext(plain)
            if ext in MEDIA_EXT:
                name += ext
        if pan_is_local():
            # 本地登录：直链只能现签；队列/列表里放插件播放路由（点到了再签），
            # 这样即便真被塞进 Kodi 队列也能播，而且设备端标题由插件给。
            # 有本地挂载就把挂载路径一起带上 → 音频/视频都不必碰 115 的 CDN。
            local = it.get("local") or pan_path_local(src) or pan_local_of(fid)
            return pan_play_path(fid, name, local)
        return juku_plugin_path(fid, name)

    @staticmethod
    def _queue_target(it):
        """进 Kodi 队列用的地址（3.41）。

        有本地挂载就放挂载文件：起播不必再解析，电视上 / 队列里的标题就是文件名；
        没有挂载才放插件播放路由（播到它时由 plugin_entry.py 现签）。
        """
        local = norm_path(it.get("local") or "")
        if local and os.path.isfile(local):
            return local
        return PlayerWatcher._item_target(it)

    @staticmethod
    def _items_media(items):
        """列表是音频还是视频：以标题/路径的扩展名为准（115 的 file 是带参数的直链）。"""
        for it in items:
            for cand in (it.get("title") or "", it.get("file") or ""):
                ext = file_ext(cand)
                if ext in AUDIO_EXT:
                    return "audio"
                if ext in VIDEO_EXT:
                    return "video"
        return "video"

    def _ctx_index(self, ctx, item):
        """当前播放条目在上下文里的下标；115 用直链里的 file_id 认，其它用文件路径。"""
        if not ctx or not ctx.get("items"):
            return None
        cur = norm_path((item or {}).get("file") or "")
        if not cur:
            return None
        items = ctx["items"]
        # 1) 文件路径完全一致（本地文件、媒体库文件都走这条）
        for i, it in enumerate(items):
            if norm_path(it.get("file") or "") == cur:
                return i
        # 1b) 走本地挂载起播的 115 条目：插件路由被 setResolvedUrl 解析成了真实
        #     本地路径，Kodi 回的就是 /storage/videos/CloudDrive/…（3.36 起）。
        #     不认这条，上一集/下一集就找不到当前位置，会退成 Kodi 自己的 "next"。
        for i, it in enumerate(items):
            if it.get("local") and norm_path(it["local"]) == cur:
                return i
        # 2) 115：直链里带 file_id，按它认
        fid = juku_file_id(cur)
        if fid:
            for i, it in enumerate(items):
                if it.get("fid") == fid:
                    return i
        # 2c) Emby Next Gen 代理路径：按条目 emby_id 认。
        _cur_eid = emby_eid_of(cur)
        if _cur_eid:
            for i, it in enumerate(items):
                if str(it.get("emby_id") or "") == _cur_eid:
                    return i
            return None                   # Emby Gen 路径但 eid 对不上：别走文件名兜底
        # 3) 文件名兜底：必须唯一命中。Kodi 的部分虚拟路径（strm/直链）末尾是
        #    统一的 "unknown.mp4|redirect-limit=..."，拿它当 basename 会全部同名、
        #    错认成第 0 项，所以带 | ? 的 basename 直接放弃。
        base = posixpath.basename(cur)
        if not base or "|" in base or "?" in base:
            return None
        hits = [i for i, it in enumerate(items)
                if norm_path(it.get("file") or "")
                and not norm_path(it.get("file") or "").startswith("plugin://")
                and posixpath.basename(norm_path(it.get("file") or "")) == base]
        return hits[0] if len(hits) == 1 else None

    def _ctx_listing(self, ctx, idx):
        """上下文 -> 右侧播放列表；pos 是它在 Kodi 队列里的真实下标（窗口外为 -1）。"""
        items = ctx.get("items") or []
        lo = int(ctx.get("enq_start") or 0)
        hi = int(ctx.get("enq_end") or 0)
        eps, unplayed = [], 0
        for i, it in enumerate(items):
            watched = bool(it.get("watched"))
            if not watched:
                unplayed += 1
            eps.append({
                "se": it.get("se") or "%02d" % (i + 1),
                "title": it.get("title") or pretty_name(it.get("file") or "", ""),
                "cur": i == idx,
                "watched": watched,
                "pos": (i - lo) if lo <= i < hi else -1,
                "file": self._item_target(it),
                "emby_id": it.get("emby_id") or "",
            })
        return {"mode": ctx.get("mode") or "folder", "items": eps,
                "total": len(eps), "unplayed": unplayed,
                "seasons": int(ctx.get("seasons") or 0)}

    def _queue_matches(self, plid, items):
        """Kodi 队列是不是已经就是这条列表（是就只跳位置，不再重建）。"""
        try:
            rows, _ = kodi_all("Playlist.GetItems", {
                "playlistid": plid, "properties": ["file"],
            }, "items")
        except (KodiError, ValueError, OSError):
            return False
        if len(rows) != len(items):
            return False
        for r, it in zip(rows, items):
            f = str(r.get("file") or "")
            fid = (it.get("fid") or "").strip()
            if fid:
                # 队列里可能是插件播放路由（file_id），也可能是它的本地挂载文件
                if juku_file_id(f) != fid and not (
                        it.get("local") and norm_path(f) == norm_path(it["local"])):
                    return False
            elif f != (it.get("file") or "").strip():
                return False
        return True

    def play_context(self, items, index=0, mode="folder", media=""):
        """按一条完整列表起播：队列、上一首/下一首、右侧列表三处共用同一份顺序。

        入队放到后台线程做（上百条要一两秒），接口立刻返回，页面轮询接管后续。
        """
        items = self._norm_items(items)
        if not items:
            return {"ok": False, "error": "播放列表为空"}
        try:
            index = int(index)
        except (TypeError, ValueError):
            index = 0
        index = max(0, min(len(items) - 1, index))
        media = media or self._items_media(items)
        with self.lock:
            self._pl_gen += 1
            gen = self._pl_gen
        ctx = {"items": items, "mode": mode, "media": media,
               "ts": time.time(), "enq_start": 0, "enq_end": 0,
               "last": index, "last_ts": time.time(),
               # 115 本地登录的整条列表（每一项都只有 file_id）：下标按 file_id / 挂载路径认
               "pan_local": bool(pan_is_local() and all(it.get("fid") for it in items)),
               # 刚下发起播指令的 3 秒内，GetItem 可能还指着上一条（切换空档），
               # 这段时间以内以下标为准，避免「刚点第 3 集，按下一集却跳到第 2 集」
               "cmd_index": index, "cmd_ts": time.time()}
        with self.lock:
            self._ctx = ctx
        th = threading.Thread(target=self._build_queue, args=(gen, ctx, index),
                              name="playqueue")
        th.daemon = True
        th.start()
        return {"ok": True, "action": "play_list", "index": index,
                "total": len(items), "media": media, "queued": True}

    def _build_queue(self, gen, ctx, index):
        """把上下文写进 Kodi 队列并从 index 起播；被更晚的点击取代就放弃。"""
        with self._pl_lock:
            if gen != self._pl_gen:
                return
            items = ctx["items"]
            plid = 0 if ctx.get("media") == "audio" else 1
            lo, hi = 0, len(items)
            intro = marker_intro_for_open(
                self._queue_target(items[index]),
                items[index].get("title") or "",
                season=items[index].get("season"),
                episode=items[index].get("episode"),
                showtitle=items[index].get("showtitle") or "",
                media=ctx.get("media") or "video")
            def _direct_item(it):
                try:
                    kid = int(it.get("kodi_id") or 0)
                except (TypeError, ValueError):
                    kid = 0
                if kid > 0:
                    return {"episodeid": kid}
                target = self._queue_target(it)
                if target:
                    return {"file": target}
                return None

            # ARM(CoreELEC/Amlogic) 切集规避：先停播等显示模式回界面再起播
            self._arm_prepare_switch()
            try:
                opened_direct = False
                if intro >= MARKER_MIN_INTRO:
                    cur_item = _direct_item(items[index])
                    if cur_item:
                        try:
                            # 方案A：先清队列，用 Player.Open 直接带 options.resume 起播，
                            # 起播前就落在片头结束点；再把后续集补回队列。
                            kodi_call("Playlist.Clear", {"playlistid": plid})
                            self._last_open_ts = time.time()
                            kodi_call("Player.Open", {
                                "item": cur_item,
                                "options": marker_resume_value(intro)})
                            lo = index
                            if hi - index > MAX_QUEUE:
                                hi = index + MAX_QUEUE
                            for i in range(index + 1, hi):
                                if gen != self._pl_gen:
                                    return
                                ti = _direct_item(items[i])
                                if ti:
                                    kodi_call("Playlist.Add", {
                                        "playlistid": plid, "item": ti})
                            opened_direct = True
                            print("[markers] 起播前无感跳过片头 → %ds（%s）"
                                  % (intro, items[index].get("title") or ""))
                        except KodiError:
                            opened_direct = False
                if not opened_direct and self._queue_matches(plid, items):
                    # 队列已经一致：直接定位，不打断、不重建
                    self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
                    kodi_call("Player.Open", {
                        "item": {"playlistid": plid, "position": index}})
                    if intro:
                        self._intro_seek_soon(intro, plid=plid,
                                              pos_index=index, gen=gen)
                    lo, hi = 0, len(items)
                elif not opened_direct:
                    lo, hi = 0, len(items)
                    if hi > MAX_QUEUE:
                        lo = max(0, index - MAX_QUEUE // 2)
                        hi = min(len(items), lo + MAX_QUEUE)
                        lo = max(0, hi - MAX_QUEUE)
                    kodi_call("Playlist.Clear", {"playlistid": plid})
                    for i in range(lo, hi):
                        if gen != self._pl_gen:
                            return
                        ti = _direct_item(items[i])
                        if ti:
                            kodi_call("Playlist.Add", {
                                "playlistid": plid, "item": ti})
                    if gen != self._pl_gen:
                        return
                    self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
                    kodi_call("Player.Open", {
                        "item": {"playlistid": plid, "position": index - lo}})
                    if intro:
                        self._intro_seek_soon(intro, plid=plid,
                                              pos_index=index - lo, gen=gen)
            except KodiError:
                return
            with self.lock:
                if self._ctx is ctx:
                    ctx["enq_start"], ctx["enq_end"] = lo, hi

    def _pan_context(self, parent, fid, name):
        """巨库后端：用同一目录的媒体文件建上下文，保证右侧有完整列表。

        本地登录走 `_pan_local_ctx`（当前条立刻起播、后面的后台补进 Kodi 队列），两者的差别只在「直链什么时候签」。
        """
        if pan_is_local():
            return None
        try:
            data = pan_list(str(parent))
        except (urllib.error.URLError, OSError, ValueError, RuntimeError):
            return None
        want_audio = file_ext(name) in AUDIO_EXT
        items, idx = [], -1
        for f in (data.get("files") or []):
            if f.get("folder"):
                continue
            fn = f.get("name") or ""
            if not is_media_path(fn) or (file_ext(fn) in AUDIO_EXT) != want_audio:
                continue
            items.append({"fid": f.get("id"), "file": "", "title": fn,
                          "se": "%02d" % (len(items) + 1), "watched": False})
            if f.get("id") == fid:
                idx = len(items) - 1
        if idx < 0 or len(items) < 2:
            return None
        return items, idx, ("audio" if want_audio else "video")

    # ---------------- 115 本地登录：起播一条，后面补进 Kodi 队列 ----------------
    def _pan_remember(self, fid, name):
        """记住 115 的 id → 真实文件名，供页面纠正标题（m3u8 名是 pickcode）。"""
        fid = str(fid or "").strip()
        name = str(name or "").strip()
        if not fid or not name:
            return
        with self.lock:
            self._pan_names[fid] = name
            while len(self._pan_names) > 64:
                self._pan_names.pop(next(iter(self._pan_names)))

    def _pan_name_of(self, item):
        """当前播放条目对应的 115 真实文件名；不是 115 本地播放就返回空。"""
        if not pan_is_local():
            return ""
        fid = juku_file_id((item or {}).get("file") or (item or {}).get("path") or "")
        if not fid:
            return ""
        with self.lock:
            return self._pan_names.get(fid) or ""

    def _pan_local_ctx(self, parent, fid, name):
        """本地登录的目录上下文：整条目录的顺序 + 每一项的本地挂载路径。

        3.34–3.40 是「懒队列」：Kodi 队列里只放当前这一条，列表、上下曲由本进程
        按目录顺序现签 —— 右侧列表是全的，但 **Kodi 自己播完不会接下一首**（用户
        2026-12-07 反馈「文件夹播放时列表正常、不能自动顺序播放」）。现在目录里每一项
        都带上本地挂载路径（``local``），起播后由 ``_pan_fill`` 把后面的补进 Kodi 队列，
        顺序播放就是 Kodi 原生的；没有挂载的条目放插件播放路由，播到时再现签。

        目录里只有它自己时没有列表可给，返回 None（按单条起播）。
        """
        # 先把这个目录在挂载里的位置弄清楚（补一次很轻的请求）：pan_list 给每一条
        # 标 local 时只查缓存，不先补这一次，整层文件的 local 都是空的
        pan_dir = ""
        try:
            pan_dir = pan_mount_dir(parent, fetch=True) if pan_is_local() else ""
        except Exception:                              # noqa: BLE001 —— 映射拿不到只影响 local
            pan_dir = ""
        try:
            data = pan_list(str(parent))
        except (urllib.error.URLError, OSError, ValueError, RuntimeError):
            return None
        want_audio = file_ext(name) in AUDIO_EXT
        items = []
        for f in (data.get("files") or []):
            if f.get("folder"):
                continue
            fn = f.get("name") or ""
            if not is_media_path(fn) or (file_ext(fn) in AUDIO_EXT) != want_audio:
                continue
            loc = str(f.get("local") or "").strip()
            if not loc and pan_dir and "/" not in fn:
                loc = posixpath.join(pan_dir, fn)
            items.append({"file": "", "fid": str(f.get("id") or ""), "title": fn,
                          "local": loc, "se": "%02d" % (len(items) + 1),
                          "watched": False})
        idx = next((i for i, it in enumerate(items) if it["fid"] == str(fid)), -1)
        if idx < 0:
            items.insert(0, {"file": "", "fid": str(fid), "title": name,
                             "local": pan_local_of(fid), "se": "01",
                             "watched": False})
            idx = 0
            for i, it in enumerate(items):
                it["se"] = "%02d" % (i + 1)
        if len(items) < 2:
            return None            # 目录里只有它自己：没有列表可给
        return {"items": items, "mode": "folder",
                "media": "audio" if want_audio else "video",
                "pan_dir": pan_dir, "ts": time.time(),
                # 窗口先只有当前这一条，_pan_fill 起播后往后扩
                "enq_start": idx, "enq_end": idx + 1,
                "last": idx, "last_ts": time.time(),
                "cmd_index": idx, "cmd_ts": time.time(),
                "pan_local": True}

    def _pan_target(self, ctx, idx):
        """起播第 idx 项交给 Kodi 的地址：本地挂载优先，其次现签一次（失败能立刻
        报错，风控 911 之类）再走插件播放路由。返回 (path, 错误文案)。"""
        items = (ctx or {}).get("items") or []
        if not (0 <= idx < len(items)):
            return "", "播放列表里没有这一项"
        it = items[idx]
        fid = it.get("fid") or ""
        real = it.get("title") or ""
        local = str(it.get("local") or "").strip() or pan_local_of(fid)
        if not local and (ctx or {}).get("pan_dir") and real and "/" not in real:
            local = posixpath.join(ctx["pan_dir"], real)
        if not (local and os.path.isfile(local)):
            # 挂载上没有这一条：先签一次只为「失败能立刻报错」；交给 Kodi 的仍是插件
            # 播放路由，标题由 plugin_entry.py 设 —— 直链会让设备端显示成 pickcode
            try:
                info = pan115.play_url(fid, real)
            except pan115.PanError as exc:
                return "", str(exc)
            real = info.get("name") or real
            local = ""
        return pan_play_path(fid, real, local), ""

    def _pan_start(self, ctx, idx, action):
        """本地登录的 115 文件夹：当前这条**立刻**起播，后面的在后台补进 Kodi 队列
        （``_pan_fill``）。右侧列表、上下曲仍按整条目录走；Kodi 播完会自己接下一首。"""
        items = (ctx or {}).get("items") or []
        try:
            idx = int(idx)
        except (TypeError, ValueError):
            idx = -1
        if not (0 <= idx < len(items)):
            return {"ok": False, "error": "播放列表里没有这一项"}
        path, err = PlayerWatcher._pan_target(self, ctx, idx)
        if err or not path:
            return {"ok": False, "error": err or "缺少文件 id"}
        intro = marker_intro_for_open(
            path, items[idx].get("title") or "",
            season=items[idx].get("season"), episode=items[idx].get("episode"),
            showtitle=items[idx].get("showtitle") or "",
            media=ctx.get("media") or "video")
        open_params = {"item": {"file": path}}
        if intro:
            # 4.37：直接起播的条目用 Player.Open options.resume 起始位置，
            # 从片头结束点直接开播，画面完全不出现片头
            open_params["options"] = marker_resume_value(intro)
        self._arm_prepare_switch()
        self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
        kodi_call("Player.Open", open_params)
        self._pan_remember(items[idx].get("fid"), items[idx].get("title"))
        with self.lock:
            self._pl_gen += 1               # 作废还在补队列 / 建队列的旧线程
            gen = self._pl_gen
            ctx["last"], ctx["last_ts"] = idx, time.time()
            ctx["cmd_index"], ctx["cmd_ts"] = idx, time.time()
            ctx["enq_start"], ctx["enq_end"] = idx, idx + 1
            ctx.pop("plid", None)
            self._ctx = ctx
        if len(items) - idx > 1:
            th = threading.Thread(target=PlayerWatcher._pan_fill,
                                  args=(self, gen, ctx, idx, path), name="panqueue")
            th.daemon = True
            th.start()
        out = {"ok": True, "action": action, "index": idx,
               "total": len(items), "file": path, "backend": "local"}
        if pan_path_local(path):
            out.update({"source": "mount"})
        return out

    def _pan_fill(self, gen, ctx, idx, path):
        """起播后把 ctx 里 idx 之后的条目追加进 Kodi 队列（后台线程）。

        ``Player.Open`` 是异步的：播放器先起来，Kodi 随后才把队列换成这一条（CoreELEC 盒子实测：
        起播后的头几十毫秒里队列还是上一轮的几十条），所以必须**等到**队列里确实
        只有它，再往后追加；被更晚的起播取代（gen 变了）或别人动过队列就停手。
        每追加一条就把窗口 ``enq_end`` 往后推一格，页面上的队列下标随之逐条可用。
        """
        items = ctx["items"]
        media = ctx.get("media") or "video"
        plid = 0 if media == "audio" else 1
        local = norm_path(items[idx].get("local") or "")
        fid = str(items[idx].get("fid") or "")
        want = norm_path(path)

        def mine(row_file):
            f = norm_path(str(row_file or ""))
            return bool(f) and (f == want or f == local or juku_file_id(f) == fid)

        qid = pid = None
        deadline = time.time() + 10                    # 最多等 10 秒
        while time.time() < deadline:
            if gen != self._pl_gen:
                return
            try:
                players = kodi_call("Player.GetActivePlayers") or []
            except KodiError:
                return
            if isinstance(players, list) and players:
                pid = players[0].get("playerid", 0)
                try:
                    props = kodi_call("Player.GetProperties", {
                        "playerid": pid, "properties": ["playlistid"]}) or {}
                    try:
                        q = int(props.get("playlistid", plid))
                    except (TypeError, ValueError):
                        q = plid
                    if q not in (0, 1):
                        q = plid                   # 单条起播时落在哪个队列以 Kodi 为准
                    rows, _ = kodi_all("Playlist.GetItems", {
                        "playlistid": q, "properties": ["file"]}, "items")
                except (KodiError, ValueError, OSError, AttributeError, TypeError):
                    return
                if isinstance(rows, list) and len(rows) == 1:
                    if mine(rows[0].get("file")):
                        qid = q
                        break
                    return                            # 队列里播的已不是这一条：不碰
                if isinstance(rows, list) and rows:
                    # 队列还是上一轮的样子：确认 Kodi 正在起播的就是我们这一条，再等它换
                    try:
                        cur = kodi_call("Player.GetItem", {"playerid": pid, "properties": ["file"]}) or {}
                    except KodiError:
                        return
                    if not mine((cur.get("item") or {}).get("file")):
                        return                        # 已经在播别的了：不是我们的起播
            time.sleep(0.25)
        if qid is None:
            return
        hi = min(len(items), idx + MAX_QUEUE)
        end = idx + 1
        with self.lock:
            if self._ctx is ctx:
                ctx["plid"] = qid
        for i in range(idx + 1, hi):
            if gen != self._pl_gen:
                return
            try:
                kodi_call("Playlist.Add", {
                    "playlistid": qid, "item": {"file": self._queue_target(items[i])}})
            except KodiError:
                break
            end = i + 1
            with self.lock:
                if self._ctx is ctx:
                    ctx["enq_end"] = end

    # ---------------- 设备端接管：Kodi 界面直播挂载文件也自动连播 ----------------
    def _maybe_dev_takeover(self, item):
        """探测循环挂点：正在播的文件在 115 挂载目录里、又不是本插件起的播，
        就在后台按所在目录补队列。audio 补了才能自动接下一首；video 的队列
        在 Kodi 界面单文件起播时只有一条，配合队列 repeat=all 会**原地循环
        当前文件**（2026-12-07 用户报告的设备端两个问题）。web 端的
        play_pan / play_list / play_file 都带着上下文，命中直接跳过，互不影响。
        任何失败只影响设备端连播，绝不能打断探测本身。"""
        try:
            f = str((item or {}).get("file") or "")
            root = pan_mount_root()             # 4.2：自适应探测的挂载根
            if not root or not f.startswith(root + "/"):
                return
            if not os.path.isfile(f):
                return
            ctx = self._ctx
            if ctx:
                want = norm_path(f)
                bname = f.rsplit("/", 1)[-1]
                hit = False
                for it in ctx.get("items") or []:
                    if norm_path(str(it.get("local") or "")) == want or \
                            norm_path(str(it.get("file") or "")) == want:
                        hit = True
                        break
                    # 首次浏览的目录 web 条目可能还没拿到 local（首个播放走插件
                    # 路由），光比路径会认不出「正在播的就是 ctx 这一条」→ 误判
                    # 外来播放、把 web 会话踹掉（CoreELEC 盒子实测）。条目标题就是文件名。
                    t = str(it.get("title") or "")
                    if t and t == bname:
                        hit = True
                        break
                if hit:
                    # 上下文里有这条：只有**确凿**看到队列比窗口短（设备端把队列
                    # 换成了孤零零一条）才判「旧会话已被顶掉」、接管；查询失败或
                    # 拿不到一律当「正在管理」处理 —— 补队列风暴里 GetItems 偶发
                    # 失败会被当成 0 而误踹 web 会话（CoreELEC 盒子实测）。光凭「上下文包含
                    # 这条」判也会挡死设备端：上下文一直留着，之后设备端播同目录
                    # 任何一集都永不再补队列（CoreELEC 盒子实测）。
                    # 队列查询失败或拿不到一律当「正在管理」：补队列风暴里偶发的
                    # 失败绝不能当成「队列比窗口短」而误踹 web 会话（CoreELEC 盒子实测）。
                    win = (int(ctx.get("enq_end") or 0)
                           - int(ctx.get("enq_start") or 0))
                    try:
                        qid = int(ctx.get("plid") or 0)
                        pl = kodi_call("Playlist.GetItems", {
                            "playlistid": qid, "limits": {"start": 0, "end": 0}}) or {}
                        if not pl or not isinstance(pl, dict):
                            return                  # 拿不到：宁可不接管
                        qsize = int((pl.get("limits") or {}).get("total") or 0)
                        if win >= 2 and qsize >= win:
                            return                  # 队列还匹配窗口：正在管理的会话
                    except (KodiError, TypeError, ValueError):
                        return                      # 查询失败：宁可不接管
            now = time.time()
            if now - float(getattr(self, "_last_open_ts", 0) or 0) < 8:
                return                              # 刚下发起播指令：让路（起播到
                # 登记上下文之间有几毫秒空窗，这里按时间兜住，避免接管跟自己打架）
            taken = getattr(self, "_dev_taken", None)
            if taken is None:
                taken = self._dev_taken = {}
            if now - float(taken.get(f, 0) or 0) < 20:
                return                              # 同一个文件 20 秒内只试一次
            taken[f] = now
            if len(taken) > 40:
                for k in sorted(taken, key=taken.get)[:-20]:
                    taken.pop(k, None)
            th = threading.Thread(target=PlayerWatcher._dev_takeover,
                                  args=(self, f, now), name="devqueue")
            th.daemon = True
            th.start()
        except Exception:                           # noqa: BLE001
            pass

    def _dev_takeover(self, path, decided):
        """（线程）按文件所在目录建上下文并后台补队列。

        不重新 `Player.Open` —— 设备端是用户自己在 Kodi 界面点播的，位置不能动；
        只把目录里排在它后面的条目追加进 Kodi 队列，追加仍交给 `_pan_fill`
        （等「队列只有这一条是我们」的竞态、gen 作废都和 web 端同一套）。
        """
        try:
            d = os.path.dirname(path)
            name = path.rsplit("/", 1)[-1]
            want_audio = file_ext(name) in AUDIO_EXT
            names = os.listdir(d)
            files = sorted(
                (n for n in names
                 if not n.startswith(".") and is_media_path(n)
                 and (file_ext(n) in AUDIO_EXT) == want_audio),
                key=natural_key)                    # 与 Kodi 文件列表一致：数字按数值比
            if len(files) < 2:
                return                              # 目录里就它一个：没有列表可补
            try:
                idx = files.index(name)
            except ValueError:
                return
            items = [{"file": "", "fid": "", "title": n,
                      "local": posixpath.join(d, n), "se": "%02d" % (i + 1),
                      "watched": False} for i, n in enumerate(files)]
            ctx = {"items": items, "mode": "folder",
                   "media": "audio" if want_audio else "video",
                   "pan_dir": d, "ts": time.time(),
                   "enq_start": idx, "enq_end": idx + 1,
                   "last": idx, "last_ts": time.time(),
                   "cmd_index": idx, "cmd_ts": time.time(),
                   "pan_local": True}
            # 界面单文件起播时若队列 repeat=one，补完队列也会一直重播当前这条：
            # 改回不循环。repeat=all 保留（队列补齐后就是整个文件夹顺序播、播完回头）。
            try:
                players = kodi_call("Player.GetActivePlayers") or []
                if players:
                    pid = players[0].get("playerid", 0)
                    pr = kodi_call("Player.GetProperties", {
                        "playerid": pid, "properties": ["repeat"]}) or {}
                    if str(pr.get("repeat") or "") == "one":
                        kodi_call("Player.SetRepeat", {
                            "playerid": pid, "repeat": "off"})
            except KodiError:
                pass
            with self.lock:
                cur = self._ctx
                if cur and cur.get("ts", 0) > decided:
                    return                          # 决定接管之后 web 又起了播：让位
                self._pl_gen += 1
                gen = self._pl_gen
                self._ctx = ctx
            th = threading.Thread(target=PlayerWatcher._pan_fill,
                                  args=(self, gen, ctx, idx, path),
                                  name="panqueue")
            th.daemon = True
            th.start()
        except (OSError, KodiError, ValueError):    # 目录读不到等：放弃即可
            pass

    # ---------------- 控制 ----------------
    def _stream_props(self, pid, full=False):
        props = ["currentaudiostream", "currentsubtitle", "subtitleenabled"]
        if full:
            props += ["audiostreams", "subtitles"]
        return kodi_call("Player.GetProperties", {
            "playerid": pid, "properties": props,
        }) or {}

    @staticmethod
    def _stream_index(data):
        try:
            return int((data or {}).get("index"))
        except (TypeError, ValueError):
            return None

    def _stream_state(self, pid):
        props = self._stream_props(pid)
        return {
            "aidx": self._stream_index(props.get("currentaudiostream")),
            "sidx": self._stream_index(props.get("currentsubtitle")),
            "sub_on": bool(props.get("subtitleenabled")),
        }

    @staticmethod
    def _audio_extra():
        """当前音轨的采样率与位深（补 audiostreams 里缺的那两项）。

        Kodi 21 的 audiostreams 每项都带 bitrate，但 samplerate 在多数容器里是 0
        （mkv 里没写，实测 DV 双层 remux 两条音轨都是 0）。真实值只在
        Player.Process(audiosamplerate) 里，形如 "48,000"；位深同理。
        这两个标签只反映「正在播的那一条」，前端只把它补到当前音轨上。
        """
        try:
            got = kodi_call("XBMC.GetInfoLabels", {"labels": [
                "Player.Process(audiosamplerate)",
                "Player.Process(audiobitspersample)"]}) or {}
        except Exception:
            return {}
        out = {}
        for key, label in (("samplerate", "Player.Process(audiosamplerate)"),
                           ("bits", "Player.Process(audiobitspersample)")):
            try:
                num = int(str(got.get(label, "")).replace(",", "").strip())
            except (TypeError, ValueError):
                continue
            if num > 0:
                out[key] = num
        return out

    def tracks(self, pid):
        """当前播放器的音轨与字幕清单（切轨后重新拉一次即可）。"""
        props = self._stream_props(pid, full=True)
        state = {
            "aidx": self._stream_index(props.get("currentaudiostream")),
            "sidx": self._stream_index(props.get("currentsubtitle")),
            "sub_on": bool(props.get("subtitleenabled")),
        }
        out = {"ok": True, "action": "tracks",
               "audiostreams": props.get("audiostreams") or [],
               "subtitles": props.get("subtitles") or [],
               "track_extra": self._audio_extra()}
        out.update(state)
        return out

    def set_track(self, pid, action, payload):
        """切换音轨 / 字幕，并回读实际生效的那一条。

        Kodi 的切换是异步的：调完 SetAudioStream / SetSubtitle 立刻读属性，
        头一两次可能还是旧值，所以这里重试几次再回报，前端只认回读结果。
        """
        idx = None
        off = str(payload.get("index")).lower() == "off"
        if action == "set_subtitle" and off:
            kodi_call("Player.SetSubtitle", {"playerid": pid, "subtitle": "off"})
        else:
            try:
                idx = int(payload.get("index"))
            except (TypeError, ValueError):
                return {"ok": False, "error": "缺少有效的轨道序号"}
            if idx < 0:
                return {"ok": False, "error": "缺少有效的轨道序号"}
            full = self._stream_props(pid, full=True)
            key = "audiostreams" if action == "set_audio" else "subtitles"
            known = [self._stream_index(t) for t in (full.get(key) or [])]
            if idx not in known:
                return {"ok": False, "error": "该轨道已不存在，请刷新后再选"}
            if action == "set_audio":
                kodi_call("Player.SetAudioStream", {"playerid": pid, "stream": idx})
            else:
                kodi_call("Player.SetSubtitle", {
                    "playerid": pid, "subtitle": idx, "enable": True})

        state = self._stream_state(pid)
        for _ in range(6):
            if action == "set_audio" and state["aidx"] == idx:
                break
            if action == "set_subtitle" and (
                    (off and not state["sub_on"]) or
                    (not off and state["sub_on"] and state["sidx"] == idx)):
                break
            time.sleep(0.12)
            state = self._stream_state(pid)

        out = {"ok": True, "action": action}
        out.update(state)
        return out

    def control(self, action, payload=None):
        """控制播放器。

        goto / play_pos：按当前队列下标跳转（剧集、队列列表用）。
        play_file：按文件路径播放；若该文件已在当前队列里则直接跳转，
        否则用 Player.Open 打开（文件夹列表中可能存在未入队的条目）。
        volume：设音量（0–100），不依赖当前有没有播放器。
        """
        payload = payload or {}
        if action == "volume":
            res = set_volume(payload.get("volume"))
            if res.get("ok") and isinstance(res.get("volume"), int):
                with self.lock:
                    if self.state.get("active") and self.state.get("media") == "audio":
                        self.state["volume"] = res["volume"]
            return res
        players = kodi_call("Player.GetActivePlayers") or []
        # 115 条目可以「从空闲直接起播」（插件会自己解析直链），不需要先有播放器；
        # play_list 本身带完整列表，同样允许直接起播。
        start_pan = action in ("play_file", "play_pan", "play_list") and (
            action in ("play_pan", "play_list") or juku_file_id(str(payload.get("file") or "")))
        if not players and not start_pan:
            # 播放器正在切换的空档（旧片刚停、新片还在解析）：上一首/下一首
            # 仍按列表走，不要抛「当前没有播放内容」把连播打断。
            ctx0 = self._ctx
            if action in ("next", "previous") and ctx0 and ctx0.get("last") is not None:
                target = int(ctx0["last"]) + (1 if action == "next" else -1)
                if 0 <= target < len(ctx0["items"]):
                    if ctx0.get("pan_local"):
                        return self._pan_start(ctx0, target, action)
                    return self.play_context(ctx0["items"], target,
                                             ctx0.get("mode") or "folder",
                                             ctx0.get("media") or "video")
                return {"ok": True, "action": action,
                        "index": ctx0["last"], "at_end": True}
            return {"ok": False, "error": "当前没有播放内容"}
        pid = players[0].get("playerid", 0) if players else 0

        # 4.41：片头 / 片尾手动标记（播放界面提示条的 确定 / 不再提示 / 暂不标记）
        if action in ("mark", "mark_never", "mark_dismiss"):
            return self.marker_action(action, payload)
        # 4.41：片头片尾设置面板的清除 / 恢复 / 打开面板时压住本次提示
        if action in ("mark_menu_open", "mark_clear", "mark_restore_prompt"):
            return self.marker_action(action, payload)

        # 音轨 / 字幕：查询走 Kodi 的 audiostreams / subtitles，切换后回读确认。
        # 前端只在换片或用户改选时调这几个动作，平时靠 /api/metrics 里的
        # aidx / sidx / sub_on 与播放器保持同步。
        if action == "tracks":
            return self.tracks(pid)
        if action in ("set_audio", "set_subtitle"):
            return self.set_track(pid, action, payload)

        if action in ("goto", "play_pos"):
            try:
                to = int(payload.get("position", payload.get("pos")))
            except (TypeError, ValueError):
                return {"ok": False, "error": "缺少有效的列表位置"}
            if to < 0:
                return {"ok": False, "error": "缺少有效的列表位置"}
            ctx = self._ctx
            if ctx and ctx.get("pan_local") and (
                    not ctx.get("plid") and int(ctx.get("enq_end") or 0) - int(ctx.get("enq_start") or 0) < 2):
                # 3.41：起播后的头几秒 Kodi 队列里还只有当前这一条（后面的在后台补），
                # 这时点别的行按目录下标直接起播；队列补齐后走下面的 Kodi 原生跳转
                return self._pan_start(ctx, to + int(ctx.get("enq_start") or 0), "goto")
            kodi_call("Player.GoTo", {"playerid": pid, "to": to})
            return {"ok": True, "action": "goto", "position": to}

        if action == "play_list":
            # 右侧列表整条交上来：队列、连播、上下曲、高亮从此共用同一份顺序
            items = payload.get("items") or []
            if not isinstance(items, list) or not items:
                return {"ok": False, "error": "缺少播放列表"}
            if pan_is_local():
                # 本地登录的 115 列表：当前这条立刻起播，后面的在后台补进 Kodi 队列
                norm = self._norm_items(items)
                if norm and all(it.get("fid") for it in norm):
                    try:
                        index = int(payload.get("index", 0))
                    except (TypeError, ValueError):
                        index = 0
                    index = max(0, min(len(norm) - 1, index))
                    old = self._ctx or {}
                    known = {it.get("fid"): it.get("local") for it in (old.get("items") or [])
                             if it.get("fid") and it.get("local")}
                    for it in norm:                 # 挂载路径以服务端记的为准
                        it["local"] = it.get("local") or known.get(it.get("fid")) or ""
                    ctx = {"items": norm, "mode": payload.get("mode") or "folder",
                           "media": self._items_media(norm), "ts": time.time(),
                           "enq_start": index, "enq_end": index + 1,
                           "last": index, "last_ts": time.time(),
                           "cmd_index": index, "cmd_ts": time.time(),
                           "pan_dir": old.get("pan_dir") or "",
                           "pan_local": True}
                    return self._pan_start(ctx, index, "play_list")
            return self.play_context(items, payload.get("index", 0),
                                     payload.get("mode") or "folder",
                                     payload.get("media") or "")

        if action == "play_pan":
            fid = str(payload.get("file_id") or "").strip()
            name = str(payload.get("file_name") or "").strip()
            if not fid:
                return {"ok": False, "error": "缺少文件 id"}
            if pan_is_local():
                # 本地登录。交给 Kodi 的一律是插件播放路由（标题由
                # plugin_entry.py 设），直链直接给 Player.Open 时设备端只会显示
                # URL 文件名，m3u8 就是 pickcode（3.35 修）。
                #
                # 3.36：115 被 CloudDrive 挂载时优先走本地文件。115 的下载 CDN
                # 对扫码凭证一律 403，音频只能靠这条路出声；能播就不去问 115
                # 要直链，起播更快也少一次风控机会。
                #
                # 3.41：带目录 id 就按整个目录建上下文 —— 当前这条立刻起播，
                # 后面的在后台补进 Kodi 队列，播完自动接下一首。
                parent = payload.get("parent")
                have_parent = parent is not None and str(parent).strip() != ""
                ctx = self._pan_local_ctx(parent, fid, name) if have_parent else None
                if ctx:
                    return self._pan_start(ctx, int(ctx.get("last") or 0), "play_pan")
                # （退路）目录读不到 / 目录里只有它自己：按单条起播
                local = pan_mount_file(parent, name, fetch=True) if have_parent else ""
                if not (local and os.path.isfile(local)):
                    try:
                        info = pan115.play_url(fid, name)
                    except pan115.PanError as exc:
                        return {"ok": False, "error": str(exc)}
                    local = ""
                    name = info.get("name") or name
                path = pan_play_path(fid, name, local)
                self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
                intro = marker_intro_for_open(path, name)
                open_params = {"item": {"file": path}}
                if intro:
                    open_params["options"] = marker_resume_value(intro)
                kodi_call("Player.Open", open_params)
                self._pan_remember(fid, name)
                with self.lock:
                    self._pl_gen += 1
                out = {"ok": True, "action": "play_pan", "file": path,
                       "backend": "local"}
                if local:
                    out["source"] = "mount"
                return out
            # 带目录 id 时按整个目录建列表，右侧才有完整播放列表、才能顺序播放
            parent = payload.get("parent")
            if parent is not None:
                built = self._pan_context(parent, fid, name)
                if built:
                    items, idx, media = built
                    return self.play_context(items, idx, "folder", media)
            path = juku_plugin_path(fid, name)
            self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
            intro = marker_intro_for_open(path, name)
            open_params = {"item": {"file": path}}
            if intro:
                open_params["options"] = marker_resume_value(intro)
            kodi_call("Player.Open", open_params)
            return {"ok": True, "action": "play_pan", "file": path}

        if action == "play_file":
            target = norm_path(payload.get("file") or "")
            if not target:
                return {"ok": False, "error": "缺少文件路径"}
            # 115/巨库的条目：走插件的 play_user_pan，现场重新解析直链
            # （队列里那条 URL 往往已经过期，而且大文件还绑 UA）
            tok_fid, tok_name = pan_item_ref(target)
            if tok_fid and pan_is_local():
                # 右侧列表里的 115 占位地址：能在当前上下文里定位就按上下文走，
                # 这样上一首/下一首、列表高亮才不会和播放器脱节
                ctx = self._ctx
                if ctx and ctx.get("pan_local"):
                    idx = next((i for i, it in enumerate(ctx.get("items") or [])
                                if it.get("fid") == tok_fid), -1)
                    if idx >= 0:
                        return self._pan_start(ctx, idx, "play_file")
                ctx = {"items": [{"file": "", "fid": tok_fid, "title": tok_name,
                                  "local": pan_path_local(target) or pan_local_of(tok_fid),
                                  "se": "01", "watched": False}],
                       "mode": "folder", "media": self._items_media(
                           [{"title": tok_name}]), "ts": time.time(),
                       "enq_start": 0, "enq_end": 1,
                       "last": 0, "last_ts": time.time(),
                       "cmd_index": 0, "cmd_ts": time.time(), "pan_local": True}
                return self._pan_start(ctx, 0, "play_file")
            fid = juku_file_id(target)
            if fid:
                if pan_is_local():
                    try:
                        info = pan115.play_url(fid, source_basename(target))
                    except pan115.PanError as exc:
                        return {"ok": False, "error": str(exc)}
                    real = info.get("name") or source_basename(target)
                    path = pan_play_path(fid, real)
                    self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
                    intro = marker_intro_for_open(path, real)
                    open_params = {"item": {"file": path}}
                    if intro:
                        open_params["options"] = marker_resume_value(intro)
                    kodi_call("Player.Open", open_params)
                    self._pan_remember(fid, real)
                    return {"ok": True, "action": "play_file", "file": path,
                            "backend": "local"}
                path = juku_plugin_path(fid, source_basename(target))
                self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
                intro = marker_intro_for_open(path, source_basename(target))
                open_params = {"item": {"file": path}}
                if intro:
                    open_params["options"] = marker_resume_value(intro)
                kodi_call("Player.Open", open_params)
                return {"ok": True, "action": "play_file", "file": path}
            # 本地文件：按所在目录建完整列表，起播后仍能顺序播放、上一首/下一首
            folder = posixpath.dirname(target) if "://" not in target else ""
            if folder:
                data = self._list_from_folder(folder, target)
                if data:
                    want_audio = file_ext(target) in AUDIO_EXT
                    items = [it for it in data["items"]
                             if (file_ext(it.get("file") or "") in AUDIO_EXT) == want_audio]
                    for i, it in enumerate(items):
                        if it.get("file") == target:
                            if len(items) >= 2:
                                return self.play_context(
                                    items, i, "folder",
                                    "audio" if want_audio else "video")
                            break
            props = kodi_call("Player.GetProperties", {
                "playerid": pid, "properties": ["playlistid"],
            }) or {}
            try:
                qid = int(props.get("playlistid", -1))
            except (TypeError, ValueError):
                qid = -1
            if qid >= 0:
                rows, _ = kodi_all("Playlist.GetItems", {
                    "playlistid": qid, "properties": ["file"],
                }, "items")
                for i, it in enumerate(rows):
                    if (it.get("file") or "").strip() == target:
                        kodi_call("Player.GoTo", {"playerid": pid, "to": i})
                        return {"ok": True, "action": "goto", "position": i}
            intro = marker_intro_for_open(target, source_basename(target))
            open_params = {"item": {"file": target}}
            if intro:
                open_params["options"] = marker_resume_value(intro)
            self._last_open_ts = time.time()      # 设备端接管让路标记（3.43）
            kodi_call("Player.Open", open_params)
            return {"ok": True, "action": "play_file", "file": target}

        if action in ("seek", "seek_pos"):
            # 进度条拖动定位：按秒定位到指定播放器，返回 Kodi 实际落点供前端校正
            try:
                sec = float(payload.get("seconds", payload.get("position")))
            except (TypeError, ValueError):
                return {"ok": False, "error": "缺少有效的定位时间"}
            if sec < 0:
                return {"ok": False, "error": "定位时间不能为负"}
            # 多播放器时各进度条各自指定 playerid，缺省仍用第一个
            want = payload.get("playerid")
            if want is not None:
                try:
                    want = int(want)
                except (TypeError, ValueError):
                    want = None
                if want is not None and any(
                        int(p.get("playerid", -1)) == want for p in players):
                    pid = want
            want_s = int(round(sec))
            # 先取总时长：这台 Kodi（22.x，音频/视频播放器）把 value.seconds 当「相对跳转」，
            # 用绝对值会跳错位置；百分比才是绝对定位，因此统一换算成 percentage 下发。
            pre = {}
            try:
                pre = kodi_call("Player.GetProperties", {
                    "playerid": pid,
                    "properties": ["time", "totaltime", "speed", "percentage"],
                }) or {}
            except KodiError:
                pass
            dur0 = hms_seconds(pre.get("totaltime"))
            was_paused = (pre.get("speed", 1) or 0) == 0 and bool(pre)
            if dur0 > 0:
                want_s = max(0, min(int(dur0), want_s))
                value = {"percentage": want_s * 100.0 / dur0}
            else:
                value = {"seconds": want_s}          # 拿不到时长（直播流）时才退回相对秒
            res = kodi_call("Player.Seek", {"playerid": pid, "value": value}) or {}
            verdict = str(res.get("result", "OK") or "OK").upper()
            if verdict != "OK":
                return {"ok": False, "action": "seek",
                        "error": "Kodi 未能定位（%s）" % (res.get("result") or "Failed"),
                        "result": verdict}
            # Kodi 的 Seek 是异步的：回执里的 time 还是「定位前」的位置，
            # 立刻 GetProperties 也会读到旧值。这里短轮询到真实落点（最多约 0.7s）。
            pos_s = dur_s = 0
            pct = 0.0
            paused = False
            got = False
            for _ in range(7):
                try:
                    props = kodi_call("Player.GetProperties", {
                        "playerid": pid,
                        "properties": ["time", "totaltime", "speed", "percentage"],
                    }) or {}
                except KodiError:
                    break
                tval = props.get("time")
                if isinstance(tval, dict):      # 0 秒也要认，不能用 or 兜底
                    pos_s = hms_seconds(tval)
                ttot = props.get("totaltime")
                if isinstance(ttot, dict):
                    dur_s = hms_seconds(ttot) or dur_s
                pct = float(props.get("percentage", 0) or 0)
                paused = (props.get("speed", 0) or 0) == 0
                got = True
                if abs(pos_s - want_s) <= 2:
                    break
                time.sleep(0.1)
            if not got and want_s > 0:
                pos_s = min(want_s, dur_s) if dur_s else want_s   # 播完/停掉时的兜底
            # 部分播放器 seek 后会自己恢复播放，暂停态拖动要保持暂停
            if was_paused and not paused:
                try:
                    kodi_call("Player.PlayPause", {"playerid": pid, "play": False})
                    paused = True
                except KodiError:
                    pass
            if dur_s > 0:
                pct = max(0.0, min(100.0, pos_s * 100.0 / dur_s))
            # 立刻把落点写回缓存状态，metrics 不用等下一轮探测
            # （只针对当前展示的那个播放器，多播放器时别串台）
            if players and pid == players[0].get("playerid", -1):
                with self.lock:
                    st = dict(self.state or {})
                    if st.get("active"):
                        st.update({"position": pos_s, "duration": dur_s,
                                   "progress": round(pct, 1), "paused": paused})
                        self.state = st
            return {"ok": True, "action": "seek", "playerid": pid, "result": verdict,
                    "position": pos_s, "duration": dur_s,
                    "progress": round(pct, 1), "paused": paused}

        if action == "toggle":
            kodi_call("Player.PlayPause", {"playerid": pid, "play": "toggle"})
        elif action in ("next", "previous"):
            # 有播放上下文时按列表下标走绝对值，绝不依赖 Kodi 的 "next" 猜测，
            # 也不会跨越列表边界或跳集；窗口外则重建队列后从目标项起播。
            step = 1 if action == "next" else -1
            ctx = self._ctx
            cur = None
            if ctx:
                try:
                    res = kodi_call("Player.GetItem", {
                        "playerid": pid, "properties": ["file"],
                    }) or {}
                    cur = self._ctx_index(ctx, res.get("item") or {})
                except KodiError:
                    cur = None
                if cur is None and time.time() - float(ctx.get("last_ts") or 0) < 15:
                    cur = ctx.get("last")      # 刚切过去的空档：GetItem 还没就绪
                if time.time() - float(ctx.get("cmd_ts") or 0) < 3.0:
                    cur = ctx.get("cmd_index", cur)   # 刚下发起播指令：以指令下标为准
            if ctx and cur is not None:
                target = cur + step
                if target < 0 or target >= len(ctx["items"]):
                    return {"ok": True, "action": action, "index": cur, "at_end": True}
                lo = int(ctx.get("enq_start") or 0)
                hi = int(ctx.get("enq_end") or 0)
                if ctx.get("pan_local") and not (
                        ctx.get("plid") is not None and lo <= target < hi):
                    # 115 本地登录：目标还没补进 Kodi 队列（起播后的头几秒 / 在窗口之前），
                    # 直接从它起播、后台再往后补 —— 比整条重建快得多
                    return self._pan_start(ctx, target, action)
                if lo <= target < hi:
                    kodi_call("Player.GoTo", {"playerid": pid, "to": target - lo})
                    ctx["cmd_index"] = target      # 连点下一集：以下一条指令为基准
                    ctx["cmd_ts"] = time.time()
                    return {"ok": True, "action": action, "index": target}
                self.play_context(ctx["items"], target,
                                  ctx.get("mode") or "folder",
                                  ctx.get("media") or "video")
                return {"ok": True, "action": action, "index": target, "rebuild": True}
            kodi_call("Player.GoTo", {
                "playerid": pid, "to": "next" if step > 0 else "previous"})
        elif action == "stop":
            kodi_call("Player.Stop", {"playerid": pid})
        else:
            return {"ok": False, "error": "未知操作"}
        return {"ok": True, "action": action}

    def queue(self, around=3):
        """返回当前队列中当前位置附近的条目，供"播放列表"面板使用。"""
        players = kodi_call("Player.GetActivePlayers") or []
        if not players:
            return {"ok": True, "items": [], "pos": 0, "size": 0}
        pid = players[0].get("playerid", 0)
        props = kodi_call("Player.GetProperties", {
            "playerid": pid, "properties": ["position", "playlistid"],
        }) or {}
        qid = props.get("playlistid", -1)
        cur = props.get("position", 0)
        start = max(0, cur - around)
        res = kodi_call("Playlist.GetItems", {
            "playlistid": qid,
            "limits": {"start": start, "end": start + around * 2 + 1},
            "properties": ["title", "showtitle", "season", "episode", "duration"],
        }) or {}
        items = []
        for i, it in enumerate(res.get("items", []) or []):
            idx = start + i
            name = it.get("title") or it.get("label") or ""
            if it.get("type") == "episode" and it.get("showtitle"):
                try:
                    name = "S%02dE%02d %s" % (int(it.get("season", 0)), int(it.get("episode", 0)), name)
                except (TypeError, ValueError):
                    pass
            items.append({"i": idx, "name": name, "current": idx == cur})
        return {
            "ok": True, "items": items, "pos": cur,
            "size": (res.get("limits", {}) or {}).get("total", len(items)),
        }


# --------------------------------------------------------------------------
# 内存 / 运行时间
# --------------------------------------------------------------------------
def mem_info():
    """内存占用（MB）。1s 缓存：/proc/meminfo 在同一帧里会被快照与功耗兜底各读一次。"""
    return _MEM_INFO.get(_mem_info_read)


def _mem_info_read():
    if IS_WIN:
        return win_mem_info()
    data = {}
    for line in read_text("/proc/meminfo", "").splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        try:
            data[k.strip()] = int(v.split()[0])   # kB
        except (ValueError, IndexError):
            continue
    total = data.get("MemTotal", 0)
    avail = data.get("MemAvailable")
    if avail is None:
        avail = data.get("MemFree", 0) + data.get("Buffers", 0) + data.get("Cached", 0)
    used = max(0, total - avail)
    return {
        "total_mb": int(round(total / 1024.0)),
        "used_mb": int(round(used / 1024.0)),
        "avail_mb": int(round(avail / 1024.0)),
        "pct": round(used * 100.0 / total, 1) if total else 0.0,
    }


def mem_total_mb():
    """物理内存可见总量（kB → MB），仅在没有 SMBIOS 时兜底用。"""
    return mem_info()["total_mb"]


def uptime_seconds():
    """开机时长（秒）。1s 缓存：/proc/uptime 本身就是秒级精度。"""
    return _UPTIME.get(_uptime_read)


def _uptime_read():
    if IS_WIN:
        return win_uptime()
    txt = read_text("/proc/uptime", "0")
    try:
        return int(float(txt.split()[0]))
    except (ValueError, IndexError):
        return 0


# --------------------------------------------------------------------------
# 主机名：只取「系统配置名」，不读 DMI/型号、不做任何大小写归一化
#
# socket.gethostname() 返回的就是内核 hostname，即 LibreELEC 里
# 「设置 → LibreELEC → 网络 → 主机名」所配的值：
#   /etc/hostname -> /proc/sys/kernel/hostname（软链）
#   持久化副本 /storage/.cache/hostname
# 该值原样显示（例如 living-room），不得转小写或改写首字母。
# --------------------------------------------------------------------------
BAD_HOSTS = {"localhost", "localhost.localdomain", "(none)", "none", ""}


def host_name():
    """系统配置的主机名，原样返回；无效时返回明确兜底。"""
    h = (socket.gethostname() or "").strip()
    if h and h.lower() not in BAD_HOSTS:
        return h
    return "未知设备"


# --------------------------------------------------------------------------
# 主板 / 内核：两块「装好就不会变」的静态信息，进程内取一次即缓存
#
# 三平台读法不同、对外格式一致（{vendor,name,label} / {os,release,label}）：
#   Linux    /sys/class/dmi/id/board_*，与 SMBIOS Type 2 同源；
#            ARM 盒子没有 DMI，退回设备树 /proc/device-tree/model（机型名）
#   Windows  Win32_BaseBoard（WMI，取一次约 0.4 s，之后走缓存）
# 内核只用 os.uname / sys.getwindowsversion，不引入 platform 模块（理由同 cpu_arch）。
# 取不到一律返回空串：前端把空值显示成「—」，不猜、不编。
# --------------------------------------------------------------------------
_SYSINFO = {}
# 4.33：系统信息清单（顶栏「系统信息」面板）缓存。
# 4.37（用户 2026-12-16）：面板改成和主页同节拍（1 秒）刷新，整体缓存从 30 秒降到 1 秒——
# 只起「多台手机同时开着面板时同一秒只算一次」的合并作用；装机后不会变的重读数项
# （CPU 缓存拓扑、PCI 控制器枚举、nvidia-smi）另走 _sys_static 按 60 秒复用。
_SYS_INV = {"ts": 0.0, "data": None}
_SYS_INV_LOCK = threading.Lock()
_SYS_INV_TTL = 1.0
_SYS_STATIC = {}            # key → (取数时刻, 值)
_SYS_STATIC_LOCK = threading.Lock()
_SYS_STATIC_TTL = 60.0


def _first_text(*paths):
    """按顺序取第一个非空文件内容（DMI 字段名各机型不一致）。"""
    for p in paths:
        t = read_text(p, "")
        if t:
            return t.replace("\x00", "").strip()
    return ""


# Amlogic 盒子的 /proc/device-tree/model 往往只写厂商名，真正能认出机器的是
# compatible 里的芯片家族串（"amlogic,g12b"）。只做家族→型号的直译，认不出就留空，不猜。
_AMLOGIC_SOC = {
    "gxbb": "S905", "gxl": "S905X", "gxm": "S912", "g12a": "S905X2",
    "g12b": "S922X/A311D", "sm1": "S905X3", "sc2": "S905X4", "tm2": "S905X5",
}


_DT_COMPAT = ("/proc/device-tree/compatible",
              "/sys/firmware/devicetree/base/compatible")


def _dt_soc():
    """从设备树 compatible 推断 SoC；认不出返回空串。"""
    for p in _DT_COMPAT:
        try:
            with open(p, "rb") as f:
                raw = f.read().decode("ascii", "ignore")
        except (OSError, IOError):
            continue
        for token in raw.replace("\x00", ",").split(","):
            hit = _AMLOGIC_SOC.get(token.strip().lower())
            if hit:
                return hit
    return ""


def board_info():
    """主板厂商 + 型号。返回 {vendor, name, label}。"""
    if "board" in _SYSINFO:
        return _SYSINFO["board"]
    vendor = name = ""
    if IS_WIN:
        data = _ps_json("Get-CimInstance Win32_BaseBoard | "
                        "Select-Object Manufacturer,Product | ConvertTo-Json -Compress")
        if isinstance(data, list):
            data = data[0] if data else None
        if isinstance(data, dict):
            vendor = str(data.get("Manufacturer") or "").strip()
            name = str(data.get("Product") or "").strip()
    else:
        vendor = _first_text("/sys/class/dmi/id/board_vendor",
                             "/sys/class/dmi/id/sys_vendor")
        name = _first_text("/sys/class/dmi/id/board_name",
                           "/sys/class/dmi/id/product_name")
        if not name:
            # CoreELEC 这类没有 SMBIOS 的盒子：model 多半只是厂商名，
            # 再拿 compatible 补一个 SoC，拼成「厂商 + 芯片型号」才认得出机器
            model = _first_text("/proc/device-tree/model",
                                "/sys/firmware/devicetree/base/model")
            if model:
                vendor = vendor or model
                name = _dt_soc()
    if name.strip().lower() in _BAD_VENDOR:
        name = ""
    short = _strip_legal(vendor) if vendor.strip().lower() not in _BAD_VENDOR else ""
    out = {"vendor": short or vendor, "name": name,
           "label": (short + " " + name).strip() or name or vendor}
    _SYSINFO["board"] = out
    return out


def kernel_info():
    """内核标识：Linux 用 uname 的 release，Windows 用 NT 版本号。"""
    if "kernel" in _SYSINFO:
        return _SYSINFO["kernel"]
    osname = release = ""
    label = ""
    if IS_WIN:
        osname = "Windows"
        try:
            v = sys.getwindowsversion()
            release = "%d.%d.%d" % (v.major, v.minor, v.build)
        except (AttributeError, ValueError):
            release = ""
        label = ("NT " + release).strip()
    else:
        try:
            release = os.uname().release
        except (AttributeError, OSError):
            release = ""
        for line in _first_text("/etc/os-release", "/usr/lib/os-release").splitlines():
            if line.startswith("NAME="):
                osname = line.split("=", 1)[1].strip().strip('"')
                break
        label = (osname + " " + release).strip()
    out = {"os": osname, "release": release, "label": label}
    _SYSINFO["kernel"] = out
    return out


def sys_info():
    """主板 + 内核，任何一路失败都不影响另一路。"""
    try:
        board = board_info()
    except Exception:                        # noqa: BLE001
        board = {"vendor": "", "name": "", "label": ""}
    try:
        kern = kernel_info()
    except Exception:                        # noqa: BLE001
        kern = {"os": "", "release": "", "label": ""}
    return {"board": board, "kernel": kern}


def _hw_cmd(cmd, timeout=3):
    """只读命令的统一兜底：超时 / 命令不存在 / 权限不足都返回空串，不抛。"""
    try:
        p = subprocess.run(list(cmd), stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=timeout, check=False)
        return p.stdout.decode("utf-8", "replace").strip()
    except Exception:                            # noqa: BLE001
        return ""


def _os_release_value(key):
    for p in ("/etc/os-release", "/usr/lib/os-release"):
        for line in read_text(p).splitlines():
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


def _dmi_text(*names):
    return _first_text(*["/sys/class/dmi/id/" + n for n in names])


def _chassis_name(v):
    table = {"2": "卧式机箱", "3": "塔式", "4": "微型塔", "5": "便携",
             "6": "笔记本", "7": "服务器", "8": "机架式", "9": "迷你塔",
             "10": "一体机", "11": "小型机箱", "12": "紧凑型", "13": "登山者",
             "14": "笔记本", "15": "Dock", "16": "笔记本", "17": "手持设备",
             "18": "机顶盒", "19": "低轮廓", "20": "立式", "21": "开放式",
             "22": "开放式桌面"}
    return table.get(str(v or "").strip(), str(v or "").strip())


def _sys_gb(mb):
    try:
        n = float(mb or 0)
        return ("%.1f GB" % (n / 1024.0)) if n > 0 else ""
    except (TypeError, ValueError):
        return ""


def _sys_value(v):
    if v is None:
        return ""
    if isinstance(v, float):
        return ("%.1f" % v).rstrip("0").rstrip(".")
    s = str(v).strip()
    # DMI 里常见的占位串不是真实信息，面板上一律显示「—」
    if s.lower() in ("default string", "to be filled by o.e.m.", "n/a",
                     "none", "unknown", "not specified"):
        return ""
    return s


def _safe(fn, default=""):
    """系统信息面板专用：任何一条硬件路径失败都只留空，不影响其它分组。"""
    try:
        return fn()
    except Exception:                            # noqa: BLE001
        return default


def _sys_static(key, fn):
    """面板 1Hz 刷新用：装机后不会变的读数按 _SYS_STATIC_TTL 复用。

    CPU 缓存拓扑要翻 12 核 × 4 级 × 4 个文件，PCI 控制器枚举要读几十个 class 节点，
    每秒重扫一遍纯属浪费；它们最多热插拔后才变，60 秒复用足够。
    """
    with _SYS_STATIC_LOCK:
        hit = _SYS_STATIC.get(key)
    if hit and time.time() - hit[0] < _SYS_STATIC_TTL:
        return hit[1]
    val = fn()
    with _SYS_STATIC_LOCK:
        _SYS_STATIC[key] = (time.time(), val)
    return val


def _sys_disk_rpm(name):
    """机械盘转速（RPM）：udev 的 ID_ATA_ROTATION_RATE_RPM → hdparm -I → smartctl。

    内核对 SCSI 盘不提供转速节点（测试盒的 7.4 内核实测：/sys/block/sdX/device/ 下没有
    rotation_rate），所以只能问 ATA IDENTIFY：直连 SATA 盘由 udev 的 ata_id 导出
    ID_ATA_ROTATION_RATE_RPM；支持 SAT 透传的 USB 硬盘盒靠 hdparm -I；都不行再看有没有
    装 smartctl。固态报 "Solid State Device"，U 盘经 USB 桥只返回全 0 的假 IDENTIFY，
    这些情况读不出数字，一律返回 0，不猜、不冒充实测。
    """
    v = read_int("/sys/block/%s/device/rotation_rate" % name, 0)   # 内核若提供则直接用
    if v and v > 0:
        return v
    out = _hw_cmd(["udevadm", "info", "--query=property", "--name=/dev/%s" % name], 2)
    m = re.search(r"ID_ATA_ROTATION_RATE_RPM=(\d{3,6})", out or "")
    if m:
        return int(m.group(1))
    m = re.search(r"Rotation\s+Rate:\s*(\d{3,6})", _disk_hdparm(name) or "")
    if m:
        return int(m.group(1))
    out = _hw_cmd(["smartctl", "-i", "/dev/%s" % name], 2)
    m = re.search(r"Rotation\s+Rate\s*:\s*(\d+)\s*(?:rpm|RPM)", out or "")
    return int(m.group(1)) if m else 0


def _sys_add(groups, title, items):
    """4.34：分组只保留标题与条目——面板不再显示副标题/来源说明。"""
    rows = []
    for label, value in items:
        rows.append({"label": label, "value": _sys_value(value)})
    groups.append({"title": title, "items": rows})


# --------------------------------------------------------------------------
# 4.36：系统信息面板的补全读取。全部在 测试盒（LibreELEC Hades，内核 7.4）上逐项核对过
# 内核节点，只读 /proc、/sys 与系统自带的 lspci / udevadm / hdparm，读不到一律留空。
# --------------------------------------------------------------------------
LSPCI_MM_CACHE = None       # None=未读；dict=槽位→{class,vendor,device,svendor,sdevice}


def _lspci_mm():
    """lspci -mm（机器可读格式）解析成 {槽位: 各字段}，进程内只跑一次。

    普通的 lspci -nn 把厂商名、型号名写在同一行里，要拆开只能靠猜；-mm 每个字段都带
    引号，型号 / 厂商 / 子系统厂商（板卡厂）各归各位，测试盒实测：
      09:00.0 "VGA compatible controller" "Advanced Micro Devices, Inc. [AMD/ATI]"
              "Ellesmere [Radeon RX 470/480/...]" -re7 -p00 "XFX Pine Group Inc." "Device 9580"
    没有 lspci（CoreELEC ARM 镜像）时返回空表。
    """
    global LSPCI_MM_CACHE
    if LSPCI_MM_CACHE is None:
        recs = {}
        for line in (_hw_cmd(["lspci", "-mm"], 5) or "").splitlines():
            q = re.findall(r'"((?:[^"\\]|\\.)*)"', line)
            if len(q) < 3:
                continue
            recs[line.split()[0].lower()] = {
                "class": q[0], "vendor": q[1], "device": q[2],
                "svendor": q[3] if len(q) > 3 else "",
                "sdevice": q[4] if len(q) > 4 else "",
            }
        LSPCI_MM_CACHE = recs
    return LSPCI_MM_CACHE


def _pci_slot(path):
    """sysfs 设备目录 → lspci 的槽位号（域为 0 时 lspci 省略 "0000:"）；不是 PCI 设备返回空串。"""
    if not path:
        return ""
    try:
        s = os.path.basename(os.path.realpath(path)).lower()
    except (OSError, ValueError):
        return ""
    if not re.fullmatch(r"(?:[0-9a-f]{4}:)?[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]", s):
        return ""
    return s[5:] if s.startswith("0000:") else s


def _lspci_rec(path):
    return _lspci_mm().get(_pci_slot(path)) or {}


def _pci_short_vendor(v):
    """lspci 厂商名的短写：带方括号缩写就用缩写（"…Inc. [AMD]" → "AMD"），否则剥掉法律后缀。"""
    v = (v or "").strip()
    m = re.search(r"\[([^\]]+)\]\s*$", v)
    if m:
        return m.group(1).strip()
    return _strip_legal(v)


# PCI 基类 0x01（大容量存储）的子类
_PCI_STORAGE_SUB = {
    0x01: "IDE 控制器", 0x04: "RAID 控制器", 0x05: "ATA 控制器",
    0x06: "SATA 控制器", 0x07: "SAS 控制器", 0x08: "NVMe 控制器",
}


def storage_controllers():
    """PCI 上的存储控制器：[{sub, label, name, driver}]；非 Linux 返回空表。

    只枚举 PCI 设备——内核启动时就编好了号，不依赖驱动有没有加载。所以 Hades 这类
    用启动参数屏蔽了 AHCI / NVMe 驱动的系统，照样能看到控制器本身（测试盒：3 个 SATA
    控制器全部「无驱动」，机械硬盘因此连设备节点都没有）。
    """
    out = []
    for d in sorted(glob.glob("/sys/bus/pci/devices/*")):
        try:
            cls = int(read_text(os.path.join(d, "class"), "0"), 16)
        except ValueError:
            continue
        if (cls >> 16) & 0xFF != 0x01:
            continue
        sub = (cls >> 8) & 0xFF
        rec = _lspci_rec(d)
        name = rec.get("device") or ""
        if name and rec.get("vendor"):
            name = (_pci_short_vendor(rec["vendor"]) + " " + name).strip()
        link = os.path.join(d, "driver")
        drv = os.path.basename(os.path.realpath(link)) if os.path.exists(link) else ""
        out.append({"sub": sub, "label": _PCI_STORAGE_SUB.get(sub, "存储控制器"),
                    "name": name, "driver": drv})
    return out


def _boot_blacklist():
    """启动参数 initcall_blacklist 屏蔽了哪类磁盘驱动："SATA" / "NVMe" / "SATA / NVMe"；没有返回空串。

    只读 /proc/cmdline 判断，不去改启动参数、也不尝试加载驱动：隐藏内置盘是为了不碰
    宿主电脑的硬盘，这个保护不该由一个监控插件去绕开。
    """
    m = re.search(r"(?:^|\s)initcall_blacklist=([^\s]+)", read_text("/proc/cmdline", ""))
    if not m:
        return ""
    items = [it.lower() for it in m.group(1).split(",")]
    out = []
    if any(k in it for it in items for k in ("ahci", "libata", "ata_piix", "sata_")):
        out.append("SATA")
    if any("nvme" in it for it in items):
        out.append("NVMe")
    return " / ".join(out)


_USB_SPEEDS = ((30000, "40 Gbps"), (15000, "20 Gbps"), (7500, "10 Gbps"),
               (2500, "5 Gbps"), (240, "480 Mbps"), (6, "12 Mbps"), (0, "1.5 Mbps"))


def disk_usb_link(name):
    """USB 盘的链路速率与设备自报的 USB 版本，如 "USB 3.2 · 5 Gbps"；非 USB 盘返回空串。

    沿 /sys/block/<name>/device 往上找到 USB 设备目录（带 idVendor 的那层）：
      speed    —— 协商后的链路速率（Mbps），只读，不发包
      version  —— 设备描述符的 bcdUSB，如 "3.20"
    """
    try:
        cur = os.path.realpath("/sys/block/%s/device" % name)
    except (OSError, ValueError):
        return ""
    for _ in range(6):
        if os.path.exists(os.path.join(cur, "idVendor")):
            break
        nxt = os.path.dirname(cur)
        if nxt == cur or nxt in ("", "/"):
            return ""
        cur = nxt
    else:
        return ""
    speed = read_int(os.path.join(cur, "speed"), 0)
    label = ""
    for lo, text in _USB_SPEEDS:
        if speed >= lo:
            label = text
            break
    m = re.match(r"(\d)\.(\d{2})", read_text(os.path.join(cur, "version"), ""))
    if m:
        minor = m.group(2).rstrip("0")
        head = "USB " + m.group(1) + ("." + minor if minor else "")
    else:
        head = "USB"
    return head + (" " + label if label else "")


def _mount_backing(path):
    """承载 path 的 (块设备, 挂载点)，取最长前缀匹配；读不到返回 ("", "")。只读 /proc/mounts。"""
    try:
        with open("/proc/mounts", "r") as f:
            lines = f.read().splitlines()
    except (OSError, IOError):
        return "", ""
    best = ("", "")
    for line in lines:
        p = line.split()
        if len(p) < 3:
            continue
        dev, mnt = p[0], p[1].replace("\\040", " ")
        if (path == mnt or path.startswith(mnt.rstrip("/") + "/")) and len(mnt) > len(best[1]):
            best = (dev, mnt)
    return best


def root_disk():
    """系统数据盘 → (块设备名如 sda, 挂载点)：LE 取 /storage，其它系统取 /；读不到返回 ("", "")。"""
    if IS_WIN:
        return "", ""
    dev, mnt = _mount_backing("/storage" if os.path.isdir("/storage") else "/")
    base = os.path.basename(dev)
    if not base or base.startswith(DISK_SKIP_PREFIX):
        return "", ""
    return re.sub(r"p?\d+$", "", base), mnt


# 指令集只挑有辨识度的几项，顺序即显示顺序；x86 与 ARM 的 flags 名不同，分表
_CPU_FEATS_X86 = (
    ("sse4_2", "SSE4.2"), ("avx", "AVX"), ("avx2", "AVX2"), ("avx512f", "AVX-512"),
    ("avx_vnni", "AVX-VNNI"), ("fma", "FMA3"), ("aes", "AES-NI"), ("pclmulqdq", "PCLMUL"),
    ("vaes", "VAES"), ("sha_ni", "SHA-NI"), ("adx", "ADX"), ("bmi2", "BMI2"),
    ("svm", "AMD-V"), ("vmx", "VT-x"),
)
_CPU_FEATS_ARM = (
    ("asimd", "NEON"), ("aes", "AES"), ("sha2", "SHA2"), ("sha3", "SHA3"),
    ("crc32", "CRC32"), ("sve", "SVE"), ("sve2", "SVE2"), ("bf16", "BF16"),
    ("i8mm", "I8MM"), ("dotprod", "DotProd"),
)


def _cpu_features(tokens, arm=None):
    """/proc/cpuinfo 的 flags 词表 → "SSE4.2 · AVX · AVX2 · FMA3 · AES-NI" 这样的短串。"""
    table = _CPU_FEATS_ARM if (IS_ARM if arm is None else arm) else _CPU_FEATS_X86
    have = set(tokens or [])
    return " · ".join(label for key, label in table if key in have)


def _fmt_kb(kb):
    if kb >= 1048576:
        return _sys_gb(kb / 1024.0)
    if kb >= 1024:
        return ("%.1f MB" % (kb / 1024.0)).replace(".0 ", " ")
    return "%d KB" % kb


def _cpu_cache_summary():
    """L1 / L2 / L3 总容量："L1 384 KB · L2 3 MB · L3 32 MB"；读不到返回空串。

    /proc/cpuinfo 的 cache size 只有一级（AMD 给的是每核 L2 的 512 KB），整机几级缓存
    各多大要读 sysfs 的 cache 拓扑：cpu*/cache/index* 按 (级别, 类型, shared_cpu_list)
    去重后逐实例累加——L1 的指令 / 数据两块同级也同共享列表，键里不带类型会少算一半；
    大小核（ARM big.LITTLE）各簇容量不同也算得对。
    """
    tot = {}
    seen = set()
    for cpu in glob.glob("/sys/devices/system/cpu/cpu[0-9]*"):
        for idx in glob.glob(os.path.join(cpu, "cache", "index*")):
            level = read_int(os.path.join(idx, "level"), 0)
            m = re.match(r"(\d+)\s*([KMG]?)B?", read_text(os.path.join(idx, "size"), ""), re.I)
            if not level or not m:
                continue
            kb = int(m.group(1)) * {"K": 1, "M": 1024, "G": 1048576}[(m.group(2) or "K").upper()]
            key = (level, read_text(os.path.join(idx, "type"), "").lower(),
                   read_text(os.path.join(idx, "shared_cpu_list"), cpu))
            if key in seen:
                continue
            seen.add(key)
            tot[level] = tot.get(level, 0) + kb
    return " · ".join("L%d %s" % (lv, _fmt_kb(tot[lv])) for lv in sorted(tot))


def _cpu_socket():
    """CPU 插槽（SMBIOS Type 4 的 Socket Designation，如 AM4 / LGA1700）；读不到返回空串。"""
    raw = _smbios_raw("4-0")
    strs = _smbios_strings(raw)
    idx = raw[4] if len(raw) > 4 else 0
    return _sys_value(strs[idx - 1].strip()) if 0 < idx <= len(strs) else ""


def _cpu_vendor_label(v):
    low = (v or "").lower()
    if "amd" in low:
        return "AMD"
    if "intel" in low:
        return "Intel"
    if not v and IS_ARM:
        return "ARM"
    return _sys_value(v)


def _fmt_duration(sec):
    """秒 → "3 天 4 小时 12 分" / "29 分 30 秒"；读不到返回空串。"""
    try:
        s = int(sec)
    except (TypeError, ValueError):
        return ""
    d, r = divmod(max(s, 0), 86400)
    h, r = divmod(r, 3600)
    m, sec2 = divmod(r, 60)
    if d:
        return "%d 天 %d 小时 %d 分" % (d, h, m)
    if h:
        return "%d 小时 %d 分" % (h, m)
    if m:
        return "%d 分 %d 秒" % (m, sec2)
    return "%d 秒" % sec2


def _with_unit(v, unit):
    """数值带单位；没有值时留空（别只剩一个孤零零的单位）。"""
    v = _sys_value(v)
    return "%s %s" % (v, unit) if v not in ("", "0") else ""


def _boot_mode():
    """启动方式：UEFI（带安全启动状态）/ Legacy BIOS；ARM 盒子与 Windows 留空。"""
    if IS_WIN or IS_ARM:
        return ""
    if not os.path.isdir("/sys/firmware/efi"):
        return "Legacy BIOS" if ARCH in ("x86", "x86_64") else ""
    sb = ""
    for p in glob.glob("/sys/firmware/efi/efivars/SecureBoot-*"):
        try:
            with open(p, "rb") as f:
                data = f.read()
        except (OSError, IOError):
            continue
        if len(data) >= 5:                 # 4 字节属性 + 1 字节取值（0 关 1 开）
            sb = " · 安全启动开" if data[4] else " · 安全启动关"
        break
    return "UEFI" + sb


def _iso_date(v):
    """SMBIOS 日期 "11/27/2019"（月/日/年）→ "2019-11-27"；其它格式原样返回。"""
    m = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{4})", (v or "").strip())
    return "%s-%02d-%02d" % (m.group(3), int(m.group(1)), int(m.group(2))) if m else (v or "")


_GL_LOG = None         # None=未读；dict=Kodi 日志里 GL_* 各自首次出现的值


def _kodi_gl_strings():
    """Kodi 日志开头的 GL_VENDOR / GL_VERSION / GLSL 版本行，进程内读一次。

    测试盒实测：GL_VERSION = OpenGL ES 3.2 Mesa 26.3.1 —— Mesa 版本只在这里有。
    """
    global _GL_LOG
    if _GL_LOG is not None:
        return _GL_LOG
    out = {}
    try:
        with open(KODI_LOG_PATH, "r") as f:
            for n, line in enumerate(f):
                if n > 5000:
                    break               # 这几行在日志开头，扫过头 5000 行还没有就放弃
                m = re.search(r"\b(GL_VENDOR|GL_RENDERER|GL_VERSION|GL_SHADING_LANGUAGE_VERSION)"
                              r"\s*[=:]\s*(.+)", line)
                if m and m.group(1) not in out:
                    out[m.group(1)] = m.group(2).strip()
                if len(out) >= 4:
                    break
    except (OSError, IOError, ValueError):
        pass
    _GL_LOG = out
    return out


def _gpu_hwmon(dev):
    """显卡自己的 hwmon 目录（dev/hwmon/hwmonN）；没有返回空串。"""
    dirs = sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*")))
    return dirs[0] if dirs else ""


def _gpu_mclk(dev):
    """显存当前频率（MHz）：amdgpu hwmon 里标签为 mclk 的 freq 通道；读不到返回 None。"""
    h = _gpu_hwmon(dev)
    if not h:
        return None
    for i in range(1, 5):
        if read_text(os.path.join(h, "freq%d_label" % i), "").strip().lower() != "mclk":
            continue
        f = read_int(os.path.join(h, "freq%d_input" % i))
        if f and f > 5000:               # 单位是 Hz
            f = round(f / 1e6)
        return f if f and 0 < f <= 20000 else None
    return None


def _dpm_range(path):
    """amdgpu 的 pp_dpm_* 档位表 → (最低, 最高) MHz；读不到返回 None。"""
    vals = [int(m.group(1)) for m in re.finditer(r"(\d+)\s*Mhz", read_text(path, ""), re.I)]
    return (min(vals), max(vals)) if vals else None


def _range_label(r):
    """(最低, 最高) → "300–1366 MHz"；只有一个档位就不带范围。"""
    if not r:
        return ""
    return "%d MHz" % r[0] if r[0] == r[1] else "%d–%d MHz" % r


def _gpu_fan_rpm(dev):
    h = _gpu_hwmon(dev)
    v = read_int(os.path.join(h, "fan1_input"), 0) if h else 0
    return v if v and 0 < v < 20000 else 0


def _gpu_pcie_link(dev):
    """当前 PCIe 链路与设备上限："2.5 GT/s ×4（上限 8 GT/s ×16）"；读不到返回空串。

    current_* 是实时协商结果（空闲时 amdgpu 会把速率降到 2.5 GT/s），max_* 是显卡自身
    的能力上限。位宽降了就是插槽本身的线数不够（测试盒：卡支持 ×16，实际协商到 ×4）。
    """
    def speed(v):
        m = re.match(r"([\d.]+)\s*GT/s", (v or "").strip(), re.I)
        try:
            return "%g GT/s" % float(m.group(1)) if m else ""     # "8.0 GT/s" → "8 GT/s"
        except ValueError:
            return ""

    def fmt(s, w):
        if s and w:
            return "%s ×%d" % (s, w)
        return s or ("×%d" % w if w else "")

    cur = fmt(speed(read_text(os.path.join(dev, "current_link_speed"), "")),
              read_int(os.path.join(dev, "current_link_width"), 0))
    cap = fmt(speed(read_text(os.path.join(dev, "max_link_speed"), "")),
              read_int(os.path.join(dev, "max_link_width"), 0))
    if not cur:
        return ""
    return cur + ("（上限 %s）" % cap if cap and cap != cur else "")


def _default_gateway():
    """默认网关：/proc/net/route 里 Destination 为 0 的那一行，十六进制小端；读不到返回空串。"""
    try:
        with open("/proc/net/route", "r") as f:
            lines = f.read().splitlines()[1:]
    except (OSError, IOError):
        return ""
    for line in lines:
        p = line.split()
        if len(p) >= 3 and p[1] == "00000000" and re.fullmatch(r"[0-9A-Fa-f]{8}", p[2]) \
                and p[2] != "00000000":
            g = p[2]
            return ".".join(str(int(g[i:i + 2], 16)) for i in (6, 4, 2, 0))
    return ""


def _dns_servers():
    out = []
    for line in read_text("/etc/resolv.conf", "").splitlines():
        p = line.split()
        if len(p) >= 2 and p[0] == "nameserver" and p[1] not in out:
            out.append(p[1])
    return " / ".join(out[:2])


def _system_inventory_build():
    """把 LE / Linux / Windows 能读到的硬件信息聚成一份「展示就绪」的清单。

    读取优先级仍是 LE / CoreELEC 的 /proc、/sys、SMBIOS(Type 17)、device tree
    优先，Kodi 日志与系统工具兜底；4.34 起面板不再展示副标题与优先级说明。
    """
    now = time.time()
    groups = []
    s = SAMPLER
    conf = CONF or {}
    dev = _safe(device_info, {}) or {}
    board = _safe(board_info, {}) or {}
    kern = _safe(kernel_info, {}) or {}
    pretty = _os_release_value("PRETTY_NAME")
    os_ver = _os_release_value("VERSION_ID")

    _sys_add(groups, "系统", [
        ("主机名", host_name()),
        ("设备展示名", dev.get("name")),
        ("硬件型号", dev.get("model") or board.get("label")),
        ("型号来源", dev.get("src")),
        ("平台", "%s / %s" % (PLATFORM, ARCH)),
        ("操作系统", pretty or kern.get("os")),
        ("系统版本", os_ver or kern.get("release")),
        ("内核版本", kern.get("release")),
        ("插件版本", VERSION),
        ("启动方式", _safe(lambda: _sys_static("boot_mode", _boot_mode), "")),
        ("运行时间", _fmt_duration(_safe(uptime_seconds, 0))),
    ])

    _sys_add(groups, "主板 / BIOS", [
        ("厂商", board.get("vendor") or _dmi_text("board_vendor", "sys_vendor")),
        ("主板型号", board.get("name")),
        ("产品名", _dmi_text("product_name") or _first_text(
            "/proc/device-tree/model", "/sys/firmware/devicetree/base/model")),
        ("产品版本", _dmi_text("product_version")),
        ("机箱类型", _chassis_name(_dmi_text("chassis_type"))),
        ("BIOS 厂商", _dmi_text("bios_vendor")),
        ("BIOS 版本", _dmi_text("bios_version")),
        ("BIOS 日期", _iso_date(_dmi_text("bios_date"))),
        ("主板序列号", _dmi_text("board_serial")),
        # 4.36：内核把系统 UUID 放在 product_uuid，旧代码读的是不存在的 uuid，一直为空
        ("系统 UUID", _dmi_text("product_uuid", "uuid")),
        ("SoC（设备树）", _dt_soc()),
    ])

    cpu_name = clean_cpu_name(conf.get("cpu_name") or (s.cpu_model if s else "")
                              or _safe(cpu_model_name, ""))
    cpuinfo = read_text("/proc/cpuinfo", "")
    cpu_vendor_raw = ""
    cache = ""
    flag_tokens = []
    for line in cpuinfo.splitlines():
        if not cpu_vendor_raw and line.lower().startswith("vendor_id"):
            cpu_vendor_raw = line.split(":", 1)[1].strip()
        if not cache and line.lower().startswith("cache size"):
            cache = line.split(":", 1)[1].strip()
        if line.lower().startswith("flags") or line.lower().startswith("features"):
            flag_tokens = line.split(":", 1)[-1].split()
            break
    max_mhz = read_int("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq", 0)
    cpu_p = {}
    cpu_p_src = ""
    try:
        if s:
            cpu_p = s.cpu_power.info() or {}
            cpu_p_src = s.cpu_power.src_label()
    except Exception:                            # noqa: BLE001
        pass
    _sys_add(groups, "处理器", [
        ("型号", cpu_name),
        ("厂商", _cpu_vendor_label(cpu_vendor() or cpu_vendor_raw)),
        ("插槽", _safe(lambda: _sys_static("cpu_socket", _cpu_socket), "")),
        ("物理核心", (s.cores if s else None) or _safe(cpu_cores, 0)),
        ("线程", (s.threads if s else None) or _safe(cpu_threads, 0)),
        ("架构", ARCH),
        ("当前频率", "%s MHz" % _sys_value(_safe(cpu_freq_mhz, 0))),
        ("最大频率", "%s MHz" % _sys_value(round((max_mhz or 0) / 1000.0))),
        # 4.36：cpuinfo 的 cache size 只有一级（AMD 给的是每核 L2 的 512 KB），改按
        # sysfs 缓存拓扑汇总 L1 / L2 / L3；读不到才退回原值
        ("缓存", _safe(lambda: _sys_static("cpu_cache", _cpu_cache_summary), "") or cache),
        ("指令集", _cpu_features(flag_tokens)),
        ("温度", "%s °C" % _sys_value(_safe(cpu_temp_c, None))),
        ("功耗", "%s W" % _sys_value(cpu_p.get("w")) if cpu_p.get("w") is not None else ""),
        ("功耗来源", cpu_p_src or cpu_p.get("src")),
    ])

    gpu_dev = s.gpu_dev if s else None
    g_temp, g_freq, g_power = (s.gpu_extra if s else (None, None, None))
    vram_total, _vram_used = (s.gpu_vram if s else (None, None))
    gl = _safe(_gl_renderer_name, "") or ""
    gl_driver = ""
    if "(" in gl and gl.endswith(")"):
        gl_driver = gl[gl.rfind("(") + 1:-1].split(",")[0].strip()
    vendor_id = (gpu_vendor(gpu_dev) if gpu_dev else "").lower()
    vendor_name = {"0x1002": "AMD", "0x8086": "Intel",
                   "0x10de": "NVIDIA"}.get(vendor_id, vendor_id)
    pid = pci_device_id(gpu_dev) if gpu_dev else ""
    pci_full = ("%s:%s" % (vendor_id[2:], pid)) if vendor_id.startswith("0x") and pid else ""
    drv_path = os.path.join(gpu_dev, "driver") if gpu_dev else "/sys/class/drm/card0/device/driver"
    drv_name = os.path.basename(os.path.realpath(drv_path)) if os.path.islink(drv_path) else ""
    nv = _sys_static("nvidia_smi", lambda: _hw_cmd(
        ["nvidia-smi", "--query-gpu=name,driver_version,memory.total",
         "--format=csv,noheader"], 2))
    if "failed" in nv.lower():
        nv = ""
    # 4.36：显卡的静态规格补齐——板卡厂商（PCI 子系统）、Mesa 版本（只在 Kodi 日志里有）、
    # 核心 / 显存频率档位、风扇、功耗上限、PCIe 链路、VBIOS。前四项 测试盒实测可读，
    # NVIDIA / Intel 上对应节点不存在，各自留空。
    gls = _safe(_kodi_gl_strings, {}) or {}
    sclk_r = _safe(lambda: _dpm_range(os.path.join(gpu_dev, "pp_dpm_sclk"))) if gpu_dev else None
    mclk_r = _safe(lambda: _dpm_range(os.path.join(gpu_dev, "pp_dpm_mclk"))) if gpu_dev else None
    mclk = _safe(lambda: _gpu_mclk(gpu_dev)) if gpu_dev else None
    fan = _safe(lambda: _gpu_fan_rpm(gpu_dev), 0) if gpu_dev else 0
    cap_w = None
    hdir = _gpu_hwmon(gpu_dev) if gpu_dev else ""
    if hdir:
        cap_uw = read_int(os.path.join(hdir, "power1_cap"), 0)
        if cap_uw:
            cap_w = round(cap_uw / 1e6, 1)
    freq_range = " · ".join(x for x in (
        ("核心 " + _range_label(sclk_r)) if sclk_r else "",
        ("显存 " + _range_label(mclk_r)) if mclk_r else "") if x)
    gpu_rows = [
        ("型号", gpu_model_name(gpu_dev, s.cpu_model if s else "",
                                conf.get("gpu_name", ""))),
        ("厂商", vendor_name),
        ("板卡厂商", _pci_short_vendor(_lspci_rec(gpu_dev).get("svendor")) if gpu_dev else ""),
        ("PCI ID", pci_full),
        ("驱动", gl_driver or drv_name),
        ("图形库", gls.get("GL_VERSION", "")),
        ("GL_RENDERER", gl),
        ("显存", _sys_gb(vram_total)),
        ("显存频率", "%s MHz" % _sys_value(mclk) if mclk is not None else ""),
        ("核心频率", "%s MHz" % _sys_value(g_freq) if g_freq is not None else ""),
        ("频率范围", freq_range),
        ("温度", "%s °C" % _sys_value(g_temp) if g_temp is not None else ""),
        ("风扇", "%s RPM" % _sys_value(fan) if fan else ""),
        ("功耗", "%s W" % _sys_value(g_power) if g_power is not None else ""),
        ("功耗上限", "%s W" % _sys_value(cap_w) if cap_w is not None else ""),
        ("PCIe 链路", _safe(lambda: _gpu_pcie_link(gpu_dev), "") if gpu_dev else ""),
        ("VBIOS", read_text(os.path.join(gpu_dev, "vbios_version"), "") if gpu_dev else ""),
    ]
    if nv:
        gpu_rows.append(("NVIDIA 工具", nv.splitlines()[0]))
    _sys_add(groups, "显卡", gpu_rows)

    m = _safe(mem_info, {}) or {}
    mp = {}
    try:
        mp = (s.mem_power.info() if s else {}) or {}
    except Exception:                            # noqa: BLE001
        pass
    mem_rows = [
        ("总容量", _sys_gb(m.get("total_mb"))),
        ("已用", _sys_gb(m.get("used_mb"))),
        ("可用", _sys_gb(m.get("avail_mb"))),
        ("占用率", "%s%%" % _sys_value(m.get("pct")) if m.get("pct") is not None else ""),
        ("品牌", mp.get("brand")),
        ("代数", mp.get("gen")),
        ("频率", _with_unit(mp.get("clk") or mp.get("speed_rated"), "MHz")),
        # 4.36：形态单独给（"台式机 DIMM"），不再拿混着代数/频率的 type_label 凑
        ("形态", mp.get("form_label") or mp.get("type_label")),
        ("插槽 / 已插", "%s / %s" % (_sys_value(mp.get("slots")), _sys_value(mp.get("count")))),
        ("ECC", mp.get("ecc")),
        ("内存功耗", "%s W" % _sys_value(mp.get("power")) if mp.get("power") is not None else ""),
    ]
    mods = mp.get("items") or []
    volts = sorted(set(mod["volt"] for mod in mods
                       if isinstance(mod.get("volt"), (int, float)) and mod["volt"]))
    if volts:
        mem_rows.insert(7, ("电压", " / ".join("%s V" % _sys_value(v) for v in volts)))
    for mod in mods:
        # 测试盒实测：SMBIOS 聚合层读到品牌，但单根条目的 brand 为空；
        # 单根时用聚合品牌补回，保证逐根行也是「品牌 · 代数-容量」的品牌在前。
        brand = mod.get("brand") or (mp.get("brand") if len(mods) == 1 else "")
        val = "%s %s %s · %s" % (
            brand or "—", mod.get("type") or "",
            _sys_gb(mod.get("mb")), mod.get("part") or "未知颗粒")
        # 4.36：料号后面补 Type 17 里的规格短标（测试盒：UDIMM · 2 Rank）
        tail = [x for x in (mod.get("form_short") or "",
                            "%d Rank" % mod["ranks"] if mod.get("ranks") else "") if x]
        if tail:
            val += " · " + " · ".join(tail)
        mem_rows.append((mod.get("slot") or "DIMM", val))
    _sys_add(groups, "内存", mem_rows)

    # 4.35：存储改成每块盘一条，直接写型号 / 盘型 / 容量 / 转速（能读到才写）。
    # 原始 lsblk 表读不到机械盘转速且难读，按用户意见整行删掉。
    # 4.36：每块盘再补接口与链路（USB 速率 / SATA 代数）、标出系统盘与可用空间；
    # 另列 PCI 上的存储控制器，以及「内置硬盘被系统隐藏」的如实说明。
    disk_rows = []
    sys_disk, sys_mnt = _safe(root_disk, ("", "")) or ("", "")
    for name in _safe(list_disks, []) or []:
        size_sectors = read_int("/sys/block/%s/size" % name, 0)
        dtype = _safe(lambda n=name: disk_type(n), "")
        tr = _safe(lambda n=name: disk_transport(n), "")
        bits = []
        model = _safe(lambda n=name: disk_model(n), "")
        if model:
            bits.append(model)
        bits.append({"hdd": "机械", "ssd": "固态", "nvme": "NVMe 固态",
                     "emmc": "eMMC", "usb": "U 盘"}.get(dtype, dtype or "未知盘型"))
        cap = _sys_gb(round((size_sectors or 0) * 512.0 / 1048576.0))
        if cap:
            bits.append(cap)
        hd = ""
        if tr in ("sata", "usb", "scsi") and dtype in ("hdd", "ssd"):
            hd = _safe(lambda n=name: _disk_hdparm(n), "") or ""
        if tr == "usb":
            bits.append(_safe(lambda n=name: disk_usb_link(n), "") or "USB")
        elif tr == "sata":
            m = re.search(r"\(current:\s*([\d.]+)\s*Gb/s\)", hd)
            bits.append("SATA %s Gb/s" % m.group(1) if m else "SATA")
        elif tr == "nvme":
            bits.append("PCIe")
        elif tr == "scsi":
            bits.append("SCSI / RAID")
        elif tr == "virtio":
            bits.append("virtio")
        if dtype == "hdd":
            rpm = _safe(lambda n=name: _sys_disk_rpm(n), 0)
            if rpm:
                bits.append("%d RPM" % rpm)
        if name == sys_disk and sys_mnt:
            bits.append("系统盘")

            def _free_gb(mnt=sys_mnt):
                st = os.statvfs(mnt)
                return _sys_gb(st.f_bavail * st.f_frsize / 1048576.0)

            free = _safe(_free_gb, "")
            if free:
                bits.append("可用 %s" % free)
        disk_rows.append((name, " · ".join(bits)))

    # 存储控制器按类别归并；驱动一栏只如实写加载与否
    ctrls = _safe(lambda: _sys_static("storage_ctrls", storage_controllers), []) or []
    order = []
    by = {}
    for c in ctrls:
        b = by.setdefault(c["label"], {"names": {}, "drvs": [], "total": 0, "nodrv": 0})
        if c["label"] not in order:
            order.append(c["label"])
        if c["name"]:
            b["names"][c["name"]] = b["names"].get(c["name"], 0) + 1
        b["total"] += 1
        if c["driver"]:
            if c["driver"] not in b["drvs"]:
                b["drvs"].append(c["driver"])
        else:
            b["nodrv"] += 1
    for key in order:
        b = by[key]
        if b["nodrv"] == b["total"]:
            tail = "驱动未加载"
        elif b["nodrv"]:
            tail = "部分驱动未加载"
        else:
            tail = "驱动 " + " / ".join(b["drvs"])
        names = "、".join(n + (" ×%d" % k if k > 1 else "")
                         for n, k in b["names"].items()) or "型号未知"
        disk_rows.append((key, "%s · %s" % (names, tail)))
    hidden = _safe(_boot_blacklist, "")
    if hidden and any(not c["driver"] and c["sub"] in (0x04, 0x06, 0x07, 0x08)
                      for c in ctrls):
        note = "已被系统隐藏：启动参数 initcall_blacklist 屏蔽了 %s 驱动，内核未建立设备节点" % hidden
        if _os_release_value("VARIANT_ID").lower() == "hades":
            note += "；启动菜单改选 Run (internal disks read-only) 即可显示（只读挂载）"
        disk_rows.append(("内置硬盘", note))
    _sys_add(groups, "存储", [("磁盘", "；".join(["%s %s" % (a, b) for a, b in disk_rows]))]
             if len(disk_rows) == 1 else disk_rows)

    net_rows = []
    try:
        names = [n for n in os.listdir("/sys/class/net") if n != "lo"]
    except (OSError, IOError):
        names = []
    for name in sorted(names)[:8]:
        base = "/sys/class/net/%s" % name
        ip = _hw_cmd(["ip", "-4", "-o", "addr", "show", "dev", name], 2)
        m = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)(?:/(\d+))?", ip or "")
        addr = (m.group(1) + ("/" + m.group(2) if m.group(2) else "")) if m else ""
        # 4.36：网卡型号 / 驱动 / 双工 / MTU 都能直接读到（测试盒：Realtek RTL8111/8168 · r8169）
        rec = _lspci_rec(os.path.join(base, "device"))
        model = (_pci_short_vendor(rec.get("vendor", "")) + " " + rec.get("device", "")).strip() \
            if rec.get("device") else ""
        dlink = os.path.join(base, "device", "driver")
        drv = os.path.basename(os.path.realpath(dlink)) if os.path.exists(dlink) else ""
        speed = read_int(os.path.join(base, "speed"), 0)
        duplex = {"full": "全双工", "half": "半双工"}.get(
            read_text(os.path.join(base, "duplex"), "").strip().lower(), "")
        mtu = read_int(os.path.join(base, "mtu"), 0)
        bits = [model, drv, ("%d Mbps %s" % (speed, duplex)).strip() if speed and speed > 0 else "",
                addr or read_text(os.path.join(base, "operstate"), "").strip(),
                "MTU %d" % mtu if mtu else "",
                read_text(os.path.join(base, "address"), "").strip()]
        net_rows.append((name, " · ".join(x for x in bits if x)))
    if not net_rows:
        mac, ifc = _safe(nic_mac, ("", "")) or ("", "")
        net_rows.append((ifc or "网卡", mac))
    _sys_add(groups, "网络", [
        ("本机地址", _safe(local_ip, "")),
        ("网关", _safe(_default_gateway, "")),
        ("DNS", _safe(_dns_servers, "")),
    ] + net_rows)

    # 4.34：按审核意见移除「显示 / Kodi」「传感器」「扩展硬件」三组，
    # 以及对应的 Kodi JSON-RPC / thermal_zone / hwmon / lspci / lsusb 采集，
    # 面板只保留 系统 / 主板 / 处理器 / 显卡 / 内存 / 存储 / 网络。
    return {
        "ok": True,
        "ts": int(now),
        "v": VERSION,
        "arch": ARCH,
        "plat": PLATFORM,
        "groups": groups,
    }


def system_inventory(force=False):
    """顶栏「系统信息」面板的数据源；1 秒内复用（_SYS_INV_TTL），读失败也不影响采样线程。

    面板 1Hz 轮询，动态值（频率 / 温度 / 功耗 / 已用内存 / 运行时间 / 风扇）每秒都是新的；
    贵的静态读数在 _sys_static 里按分钟复用，所以每秒重算一次整份清单的代价很小。
    """
    now = time.time()
    with _SYS_INV_LOCK:
        cached = _SYS_INV.get("data")
        if not force and cached and now - _SYS_INV.get("ts", 0) < _SYS_INV_TTL:
            return cached
    try:
        data = _system_inventory_build()
    except Exception as exc:                     # noqa: BLE001
        data = {"ok": False, "error": str(exc), "ts": int(now), "groups": []}
    with _SYS_INV_LOCK:
        _SYS_INV["ts"] = now
        _SYS_INV["data"] = data
    return data


def warm_static_info():
    """后台预热「装好就不会变」的静态信息。

    Windows 上一次 WMI 约 0.4 s，别让第一帧 /api/metrics 卡在子进程上；
    设备型号同理（Windows 走 WMI，Linux 只是读几个文件）。
    """
    for fn in (sys_info, device_info):
        try:
            fn()
        except Exception:                    # noqa: BLE001
            pass


# --------------------------------------------------------------------------
# 采样线程：CPU 使用率必须靠两次快照做差分，不能按请求即时算
# --------------------------------------------------------------------------
class Sampler(object):
    def __init__(self, interval=1.0, smooth=0.45, conf=None):
        self.interval = interval
        self.smooth = max(0.0, min(1.0, float(smooth)))
        self.lock = threading.Lock()
        self._prev = None
        self.cpu_usage = 0.0
        self.gpu_usage = 0.0
        self.cpu_hist = []
        self.gpu_hist = []
        self.gpu_dev = find_gpu_device()
        self.cpu_model = cpu_model_name()
        self.threads = cpu_threads()
        self.cores = cpu_cores()
        self.cpu_power = CpuPower(conf or {}, gpu_dev=self.gpu_dev, interval=interval)
        self.disk_power = DiskPower(interval=interval)
        self.mem_power = MemPower(conf or {})
        # 4.22：按「当前这块卡是不是同封装核显」判断，修 AMD APU + 独显误判
        self.is_apu_flag = is_apu(self.gpu_dev)     # 核显功耗已含在 CPU 封装内，不叠加
        self.system_power = SystemPower(gpu_dev=self.gpu_dev)
        # GPU 读数每 tick 算一次，快照直接复用：以前 _sample 与 build_snapshot
        # 各读一遍同样的 sysfs，多客户端时等于成倍放大
        self.gpu_raw = None                        # 原始占用率（未平滑）
        self.gpu_extra = (None, None, None)        # (温度, 频率, 封装功耗)
        self.gpu_fan = None                        # 4.37：显卡风扇转速（RPM）
        self.gpu_vram = (None, None)               # (总量 MB, 已用 MB)
        # 4.5：实时网速（接收 Mbps），每 tick 与上一拍求差；首拍之前是 None
        self.net_mbps = None
        # ARM 专属：VDEC 解码占用。x86 / Windows 既不建采样器也不出这段数据，
        # GPU 卡仍按各自的真实计数器走。
        self.vdec = {}
        self.vdec_hist = []
        self._vdec = VDEC.Probe() if VDEC is not None else None
        try:
            # 先取一帧，避免服务刚起来的头 1 秒页面显示「GPU 不支持」
            self.gpu_raw = gpu_busy_percent(self.gpu_dev)
            self.gpu_extra = gpu_extra(self.gpu_dev)
            self.gpu_fan = gpu_fan_rpm(self.gpu_dev)
            self.gpu_vram = gpu_vram(self.gpu_dev)
        except Exception:                          # noqa: BLE001
            pass
        self._thread = threading.Thread(target=self._run, name="sampler")
        self._thread.daemon = True
        # 主板型号在 Windows 上要跑一次 WMI（约 0.4 s）：放到后台预热，
        # 别让第一帧 /api/metrics 卡在这一次子进程上
        threading.Thread(target=warm_static_info, name="sysinfo",
                         daemon=True).start()

    def start(self):
        self._thread.start()

    def _push(self, arr, val):
        arr.append(round(val, 1))
        if len(arr) > HISTORY_LEN:
            del arr[0:len(arr) - HISTORY_LEN]

    def _run(self):
        while True:
            try:
                self._sample()
            except Exception as exc:                       # 采样失败绝不能拖垮服务
                print("[warn] sample error: %r" % (exc,), file=sys.stderr)
            time.sleep(self.interval)

    def _sample(self):
        busy, total = read_cpu_stat()
        usage = self.cpu_usage
        if self._prev is not None:
            db = busy - self._prev[0]
            dt = total - self._prev[1]
            if dt > 0:
                raw = max(0.0, min(100.0, db * 100.0 / dt))
                if self.smooth > 0:
                    usage = self.cpu_usage * self.smooth + raw * (1.0 - self.smooth)
                else:
                    usage = raw
        self._prev = (busy, total)

        # 4.5：实时网速 —— 与 CPU 同一 tick 读 /proc/net/dev 求差；读不到只置空
        try:
            net = read_net_mbps()
        except Exception:                          # noqa: BLE001
            net = None

        g = gpu_busy_percent(self.gpu_dev)
        gpu_usage = self.gpu_usage if g is None else float(g)
        if g is not None and self.smooth > 0:
            gpu_usage = self.gpu_usage * self.smooth + g * (1.0 - self.smooth)

        with self.lock:
            self.cpu_usage = usage
            self.gpu_usage = gpu_usage
            self.gpu_raw = g
            self.net_mbps = net
            self._push(self.cpu_hist, usage)
            self._push(self.gpu_hist, gpu_usage)

        # CPU 功耗必须和占用率同一 tick 计算：RAPL 是能量差分，靠的是采样间隔
        self.cpu_power.sample(usage)
        self.disk_power.sample()
        # 内存只有两档：播放中或 CPU 忙时按工作档，否则按待机档
        try:
            playing = bool(WATCHER and WATCHER.state.get("active"))
        except Exception:
            playing = False
        self.mem_power.sample(usage, playing)
        # 整机功耗聚合：实测优先、分级降级（含去重），失败不影响其它采样
        try:
            extra = gpu_extra(self.gpu_dev)
        except Exception:
            extra = (None, None, None)
        # 4.24：GPU 栏显示「当前接屏卡」的功耗（extra[2] → self.gpu_extra），
        # 但整机总功耗要计入「所有独显」的功耗（枚举求和），两条轴分开。
        # 原来的 extra[2] 只取当前卡一块，核显接屏时独显功耗就丢了。
        gpu_w = all_discrete_gpu_power()
        try:
            vram = gpu_vram(self.gpu_dev)
        except Exception:
            vram = (None, None)
        try:
            gfan = gpu_fan_rpm(self.gpu_dev)       # 4.37：显卡风扇，与上面三件同一拍
        except Exception:
            gfan = None
        with self.lock:
            self.gpu_extra = extra
            self.gpu_vram = vram
            self.gpu_fan = gfan
        # VDEC 解码占用：只有 ARM 有采样器。窗口与 GPU 一样 1Hz，帧计数差分
        # 得到解码帧率，事件配对得到单帧解码耗时，两者相乘即为环上的百分比。
        if self._vdec is not None:
            try:
                st = (WATCHER.state if WATCHER else {}) or {}
            except Exception:                          # noqa: BLE001
                st = {}
            session = None
            if st.get("active") and not st.get("paused"):
                session = "%s|%s" % (st.get("track_key") or "", st.get("title") or "")
            try:
                vd = self._vdec.update(session, time.monotonic())
            except Exception as exc:                   # noqa: BLE001
                print("[warn] vdec error: %r" % (exc,), file=sys.stderr)
                vd = None
            with self.lock:
                self.vdec = vd or {}
                if vd and vd.get("new"):
                    self.vdec_hist = []
                if vd and vd.get("load") is not None:
                    self._push(self.vdec_hist, vd["load"])
        self.system_power.sample(
            self.cpu_power.info(), self.disk_power.info(),
            self.mem_power.info(), gpu_w, self.is_apu_flag)


# --------------------------------------------------------------------------
# 设备端标记已看 → 回传 Emby（3.56）
# --------------------------------------------------------------------------

_EMBY_PROXY_PATH = ("/http/movies/", "/http/tvshows/")
_EMBY_TAIL_ID = re.compile(r"/(\d{2,12})/[^/]+$")


def _kodi_emby_id(kt, kid):
    """Kodi 库条目 → (Emby 条目 id, 当前 playcount)。

    Emby-Next-Gen 代理流的 file 形如
      …/http/movies/<md5>/<x>/0/<ItemId>/m-…
      …/http/tvshows/<md5>/<x>/<SeriesId>/<EpisodeId>/e-…
    倒数第二段数字就是 Emby 条目 id（CoreELEC 盒子/小主机实测与服务器 Id 一致）。
    本地文件、115 挂载路径不带这两个前缀，直接不认（不该回传的绝不回传）。"""
    try:
        if kt == "movie":
            r = kodi_call("VideoLibrary.GetMovieDetails",
                          {"movieid": kid, "properties": ["file", "playcount"]}) or {}
            it = r.get("moviedetails") or {}
        elif kt == "episode":
            r = kodi_call("VideoLibrary.GetEpisodeDetails",
                          {"episodeid": kid, "properties": ["file", "playcount"]}) or {}
            it = r.get("episodedetails") or {}
        else:
            return None, 0
        f = it.get("file") or ""
        if not any(p in f for p in _EMBY_PROXY_PATH):
            return None, 0
        m = _EMBY_TAIL_ID.search(f)
        if not m:
            return None, 0
        return m.group(1), int(it.get("playcount") or 0)
    except Exception:                                 # noqa: BLE001
        return None, 0


def _emby_watched_bridge():
    """监听 Kodi 库更新通知，设备端手动标记已看/未看回传 Emby 服务器。

    用户实测：设备端 UI 标记已看后服务器不知道（Emby-Next-Gen 的双向同步在这
    几台盒子上没生效），只有播放进度会回传。这里补上缺的链路：连 Kodi 的
    TCP JSON-RPC（9090），收 VideoLibrary.OnUpdate 里的 playcount 变化，
    映射到 Emby 条目后调 PlayedItems POST/DELETE。断线自动重连。"""
    last = {}                             # kodi key -> 上次处理时刻（2 秒去重）
    while True:
        try:
            s = socket.create_connection(("127.0.0.1", 9090), 10)
            s.settimeout(60)
            print("[emby] 已看回传桥已连接 Kodi 9090")
            buf = b""
            try:
                while True:
                    d = s.recv(65536)
                    if not d:
                        break
                    buf += d
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if b"VideoLibrary.OnUpdate" not in line:
                            continue
                        try:
                            da = ((json.loads(line).get("params") or {})
                                  .get("data") or {})
                        except Exception:         # noqa: BLE001
                            continue
                        if "playcount" not in da or emby_client is None:
                            continue
                        it = da.get("item") or {}
                        kt, kid = it.get("type"), it.get("id")
                        if kt not in ("movie", "episode") or not kid:
                            continue
                        key = "%s:%s" % (kt, kid)
                        now = time.time()
                        if now - last.get(key, 0) < 2:
                            continue
                        last[key] = now
                        eid, pc = _kodi_emby_id(kt, kid)
                        if not eid:
                            continue
                        try:
                            emby_client.set_played(eid, pc > 0)
                            print("[emby] 设备端标记回传: %s #%s → played=%s"
                                  % (kt, eid, pc > 0))
                        except Exception as exc:  # noqa: BLE001
                            print("[warn] 已看回传失败 %s #%s: %r" % (kt, eid, exc))
            finally:
                s.close()
        except Exception:                         # noqa: BLE001
            pass
        time.sleep(5)                     # Kodi 没起/正在重启 —— 稍候重连


def _kodi_play_event_bridge():
    """4.22 无感切轨：监听 Kodi 9090 的 Player.OnAVStart / Player.OnPlay，
    出画面瞬间通知 WATCHER 设默认音轨/字幕，消除主轮询 1s 的切轨延迟。

    Kodi 的 TCP JSON-RPC 会向已连接客户端推送所有事件（含 Player.OnAVStart），
    独立常驻线程、断线自动重连，和已看回传桥互不影响。收到事件只做轻活：
    唤醒 WATCHER._on_avstart(playerid)（内部再异步取 item/设轨，不阻塞本线程）。"""
    while True:
        try:
            s = socket.create_connection(("127.0.0.1", 9090), 10)
            s.settimeout(90)
            print("[deftrack] 起播事件桥已连接 Kodi 9090（无感切轨就绪）")
            buf = b""
            try:
                while True:
                    d = s.recv(65536)
                    if not d:
                        break
                    buf += d
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        if (b"Player.OnAVStart" not in line
                                and b"Player.OnPlay" not in line):
                            continue
                        try:
                            da = ((json.loads(line).get("params") or {})
                                  .get("data") or {})
                            pid = da.get("playerid")
                        except Exception:         # noqa: BLE001
                            continue
                        if pid is None or WATCHER is None:
                            continue
                        # OnPlay 与 OnAVStart 可能都来，_deftrack_sig 去重；
                        # 都转给 _on_avstart（内部异步、非视频/Emby 自动跳过）
                        try:
                            WATCHER._on_avstart(pid)
                        except Exception as exc:  # noqa: BLE001
                            print("[warn] OnAVStart 设轨异常: %r" % (exc,),
                                  file=sys.stderr)
            finally:
                s.close()
        except Exception:                         # noqa: BLE001
            pass
        time.sleep(5)


# --------------------------------------------------------------------------
# 快照组装
# --------------------------------------------------------------------------
SAMPLER = None
CONF = None
WATCHER = None


# --------------------------------------------------------------------------
# PPI 播放信息（1.9.15）
#
# 数据由 Kodi 进程内的 service.py 每 0.5s 采一次（它才能读 Player.Process 这类
# 信息标签），POST 到本服务的 /api/ppi 暂存；页面再从这里读。
# 采集端与展示端分开的好处：collector 在 小主机 上是独立 systemd 进程，不在 Kodi
# 里，读不到任何 Kodi 信息标签。
# --------------------------------------------------------------------------
PPI_LOCK = threading.Lock()
PPI_STATE = {"ts": 0.0, "snap": None}
PPI_FRESH_S = 3.0          # 超过这个秒数没更新就标 stale（Kodi 关了/插件停了）


def ppi_store(body):
    if not isinstance(body, dict):
        return
    with PPI_LOCK:
        PPI_STATE["ts"] = time.time()
        PPI_STATE["snap"] = body


def _ppi_fill_system(snap):
    """「系统」栏里 CPU/GPU 两条：PPI 插件的 PPIClassic.* 属性取不到时，
    用本采集器的实测值补上，避免整栏全是「—」。"""
    s = SAMPLER
    secs = snap.get("secs") if isinstance(snap, dict) else None
    if s is None or not secs:
        return snap
    try:
        with s.lock:
            cpu_usage = s.cpu_usage
            gpu_usage = s.gpu_usage
            g_busy = s.gpu_raw
            g_temp = s.gpu_extra[0]
    except Exception:
        return snap
    cpu_name = clean_cpu_name(CONF.get("cpu_name") or s.cpu_model) if CONF else ""
    gpu_name = ""
    try:
        gpu_name = gpu_model_name(s.gpu_dev, s.cpu_model,
                                  CONF.get("gpu_name", "") if CONF else "")
    except Exception:
        pass
    def detail(temp, model):
        """温度/型号都没有时不要拼出「- () 型号」这种空括号。
        temp 既可能是整数摄氏度，也可能是「SoC 38°C」这样的整段文字。"""
        bits = []
        if temp:
            bits.append(temp if isinstance(temp, str) else "%d°C" % temp)
        if model:
            bits.append(str(model))
        if not bits:
            return ""
        if temp:
            return "- (%s) %s" % (bits[0], model) if model else "- (%s)" % bits[0]
        return "- %s" % model

    def temp_text(temp, src):
        """温度文字：ARM SoC 共用如实标 SoC；x86 借 CPU 温度的标 CPU（代）。"""
        if not temp:
            return ""
        if src == "soc":
            return "SoC %d°C" % temp
        if src == "cpu":
            return "CPU %d°C（代）" % temp
        return "%d°C" % temp

    for sec in secs:
        if not isinstance(sec, dict) or sec.get("t") != "系统":
            continue
        for row in sec.get("rows") or []:
            name = row.get("k")
            if name == "处理器" and row.get("v") in ("—", "", None):
                row["v"] = "%d%%" % int(round(cpu_usage))
                if not row.get("d"):
                    row["d"] = detail(cpu_temp_c(), cpu_name)
            elif name == "GPU":
                if g_busy is not None:
                    row["v"] = "%d%%" % int(round(gpu_usage))
                # 温度与型号一律以本采集器的实测为准：型号来自 Mali gpuinfo /
                # PCI ID（与主页 GPU 卡同一份），温度来自 hwmon 或 SoC 热区。
                # 原来只在 d 为空时才补，导致这里的型号是别的插件写的
                # 「ARM Mali-G52」、主页却是「Mali-G52 2 cores」，两处对不上。
                ours = detail(temp_text(g_temp, GPU_TEMP_SRC), gpu_name)
                if ours:
                    row["d"] = ours
    return snap


def ppi_payload():
    with PPI_LOCK:
        snap, ts = PPI_STATE["snap"], PPI_STATE["ts"]
    age_exact = (time.time() - ts) if ts else None
    age = round(age_exact, 1) if age_exact is not None else None
    # 页面右上角显示「延时 xxx ms」，秒的精度不够（0.5s 采样，正常 200~600ms），
    # 所以单独给一份毫秒整数；age 保留一位小数给「Ns 前」用。
    age_ms = int(round(age_exact * 1000)) if age_exact is not None else None
    if not isinstance(snap, dict):
        return {"ok": True, "stale": True, "age": None, "age_ms": None,
                "playing": False, "secs": [], "src": "kodi",
                "error": "PPI 采集未连接（Kodi 里的插件服务没在跑）"}
    out = _ppi_fill_system(dict(snap))
    out["ok"] = True
    out["age"] = age
    out["age_ms"] = age_ms
    out["stale"] = age is None or age > PPI_FRESH_S
    out["src"] = "kodi"
    return out


def gpu_reuse_for_platform(cpu_usage, cpu_hist, gpu_usage, gpu_hist, g_busy,
                           vdec=None, vdec_hist=None):
    """主页 GPU 卡的负载口径。

    ARM：mpgpu 利用率在本版内核恒为 0（播 4K、切界面都不动），改用 Amlogic
    VDEC 的解码占用（单帧解码耗时 × 实测帧率）。没在解码 / 软解 / debugfs 读不到
    时给出空值让界面显 —，不拿 CPU 负载冒充、也不补 0。
    x86 / Windows 有真计数器，原样返回，行为不变。
    """
    if not IS_ARM:
        return gpu_usage, gpu_hist, g_busy
    load = (vdec or {}).get("load")
    if load is None:
        return None, [], None
    return load, list(vdec_hist or []), load


def player_position_live():
    """4.17 动态歌词专用：直读 Kodi 的**亚秒精度**播放位置，供前端高频刷新歌词定位。

    为什么不复用 /api/metrics 里的 player.position：
      * 那条链路由 PlayerWatcher 1 秒采一次（_run 里 sleep(1.0)），位置最旧能差 1 秒；
      * Kodi 的 time 只有整秒，被截断（pos_s=int(...)），再丢最多 1 秒；
      * 歌词按行滚，1~2 秒一跳，这两项叠加就是用户看到的 2~3 秒滞后。

    这里现取现算：percentage 是 Kodi 给的浮点百分比（亚秒精度），用它 × totaltime
    得到精确秒数；speed==0 表示暂停，暂停时位置不动，前端据此停表。
    只调用 Player.GetProperties 一次，开销远小于整份 metrics，局域网 200ms 轮询无压力。
    返回 {ok, active, position, duration, paused, track_key}；任何异常都返回 inactive，
    前端会退回 metrics 里的整数 position，绝不影响播放主流程。
    """
    out = {"ok": True, "active": False, "position": 0.0, "duration": 0.0,
           "paused": False, "track_key": "", "title": ""}
    # 曲目身份：与 /api/metrics 同源（同一份 WATCHER.state），零额外 RPC。
    # 前端拿它校验 player-pos 位置是否属于当前歌词，防止切歌瞬间新曲 position
    # 套到旧歌词上导致歌词回滚。切歌后 state.title 会随 1Hz 采样更新。
    try:
        _st = (WATCHER.state if WATCHER else {}) or {}
        out["title"] = _st.get("title") or ""
    except Exception:                                   # noqa: BLE001
        pass
    try:
        players = kodi_call("Player.GetActivePlayers") or []
        if not players:
            return out
        pid = players[0].get("playerid")
        if pid is None:
            return out
        props = kodi_call("Player.GetProperties", {
            "playerid": pid,
            "properties": ["speed", "time", "totaltime", "percentage", "playlistid"],
        }) or {}
        if not props:
            return out
    except Exception as exc:                        # noqa: BLE001
        out["error"] = repr(exc)[:200]
        return out

    speed = props.get("speed", 0) or 0
    pct = props.get("percentage", 0) or 0
    try:
        tt = props.get("totaltime") or {}
        dur = (int(tt.get("hours", 0)) * 3600 + int(tt.get("minutes", 0)) * 60
               + int(tt.get("seconds", 0)))
    except (TypeError, ValueError):
        dur = 0
    try:
        t = props.get("time") or {}
        sec_int = (int(t.get("hours", 0)) * 3600 + int(t.get("minutes", 0)) * 60
                   + int(t.get("seconds", 0)))
    except (TypeError, ValueError):
        sec_int = 0
    # 亚秒精度：percentage×duration 是浮点；拿不到就退回整秒 time
    pos = float(sec_int)
    try:
        pf = float(pct)
        if pf > 0 and dur > 0:
            precise = pf * dur / 100.0
            if 0 <= precise <= dur + 1:
                pos = precise
    except (TypeError, ValueError):
        pass

    out.update({"active": True, "position": round(max(0.0, pos), 3),
                "duration": dur, "paused": (speed == 0),
                "track_key": "%s/%s" % (props.get("playlistid", 0), pid)})
    return out


def build_snapshot(client_eps_sig=""):
    global SAMPLER, CONF
    s = SAMPLER
    with s.lock:
        cpu_usage = s.cpu_usage
        gpu_usage = s.gpu_usage
        cpu_hist = list(s.cpu_hist)
        gpu_hist = list(s.gpu_hist)
        # GPU 温度/频率/功耗/显存/原始占用都由采样线程 1Hz 算好，这里只取结果：
        # 原来每帧再读一遍同样的 sysfs，多客户端时是成倍的重复 I/O
        g_temp, g_freq, g_power = s.gpu_extra
        vram_total, vram_used = s.gpu_vram
        g_fan = getattr(s, "gpu_fan", None)      # 4.37：显卡风扇转速（RPM）
        g_busy = s.gpu_raw
        vdec = dict(s.vdec or {})
        vdec_hist = list(s.vdec_hist)
        net_mbps = s.net_mbps
    gpu_usage, gpu_hist, g_busy = gpu_reuse_for_platform(
        cpu_usage, cpu_hist, gpu_usage, gpu_hist, g_busy, vdec, vdec_hist)
    usage_src = 'vdec' if IS_ARM else None
    up = uptime_seconds()
    now = int(time.time())

    try:
        load1 = round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        load1 = None

    host = host_name()
    try:
        cpu_power = s.cpu_power.info()
        cpu_power_label = s.cpu_power.src_label()
    except Exception:
        cpu_power, cpu_power_label = {"w": None, "src": "none"}, POWER_SRC_LABEL["none"]
    try:
        disk_power = s.disk_power.info()
    except Exception:
        disk_power = {"count": 0, "type": "none", "type_label": "未识别",
                      "model": "", "names": [], "items": [], "power": None,
                      "busy": 0.0, "supported": False}
    try:
        mem_power = s.mem_power.info()
    except Exception:
        mem_power = {"count": 0, "slots": None, "total_mb": None,
                     "type_label": "未识别", "gen": "未识别", "clk": 0,
                     "speed_rated": 0, "brand": "", "form": "none",
                     "idle": None, "active": None, "power": None,
                     "state": "idle", "src": "none", "items": [],
                     "supported": False}

    # 整机功耗由 SystemPower 统一裁决：实测优先（ACPI 表 / RAPL psys / dram），
    # 否则分项实测+估算求和，全无实测则纯功率估算。去重与可信度标注都在其内完成。
    # 这里同时保留 power_total / power_total_src 两个旧字段，兼容老前端。
    try:
        power_obj = s.system_power.info()
    except Exception:
        power_obj = {"total": None, "src": "est", "src_label": "功率估算:",
                     "note": "", "measured": False, "confidence": "low",
                     "sensors": []}
    power_total = power_obj.get("total")
    power_total_src = power_obj.get("src", "none")

    # 4.5：趋势栏那格「风扇」默认隐藏（FAN_ENABLED 只管它，fan_ui 随之为假）。
    # 4.37：CPU 风扇改显示在 CPU 卡上（与 GPU 卡对称），所以读数本身每拍都取；
    # read_fan_rpm 自带 2 秒缓存。顶部的 fan_rpm / fan_src 原样保留给旧风扇栏。
    fan_rpm, fan_src = read_fan_rpm()
    # Windows 传感器通道的来源标注（非 Windows 上是空 dict，字段自然缺省）
    sb = _sensor_bundle()
    sg = sb.get("gpu") or {}

    return {
        "ok": True,
        "app": APP_NAME,
        "v": VERSION,
        "arch": ARCH,
        "plat": PLATFORM,
        # 有真实风扇读数就把那一栏打开；没有则沿用平台默认（Windows/ARM 隐藏）
        "fan_ui": bool(FAN_ENABLED and (FAN_UI or fan_rpm is not None)),
        # 4.5：实时网速栏（接收 Mbps，顶替风扇栏的位置）；Windows 没有数据源，不出这一栏
        "net_ui": bool(NET_UI),
        "net_mbps": net_mbps,
        "ts": now,
        "boot_ts": now - up,
        "host": host,
        # 顶栏展示名：硬件型号优先，探测不到 / 占位串 / 全空才回退主机名。
        # host 仍然保留内核 hostname，便于诊断与老前端兼容。
        "device": device_info(),
        "uptime": {"s": up},
        # 主板型号 / 内核版本：静态信息，取一次缓存（见 sys_info）
        "sysinfo": sys_info(),
        "cpu": {
            "name": clean_cpu_name(CONF.get("cpu_name") or s.cpu_model),
            "threads": s.threads,
            "cores": s.cores,
            "usage": round(cpu_usage, 1),
            "temp": cpu_temp_c(),
            "freq": cpu_freq_mhz(),
            "power": cpu_power["w"],
            "power_src": cpu_power["src"],
            "power_label": cpu_power_label,
            # 4.37：CPU 风扇转速（RPM），读不到为 null，前端不占位
            "fan": fan_rpm,
            "fan_src": fan_src,
            "hist": cpu_hist,
        },
        "gpu": dict({
            "name": gpu_model_name(s.gpu_dev, s.cpu_model, CONF.get("gpu_name", "")),
            "usage": None if g_busy is None else round(gpu_usage, 1),
            "supported": g_busy is not None,
            "temp": g_temp,
            "freq": g_freq,
            "power": g_power,
            # 4.37：显卡风扇转速（RPM，显卡 hwmon 实测）；Windows 厂商接口只有百分比 fan_pct
            "fan": g_fan if isinstance(g_fan, int) and g_fan > 0 else None,
            "fan_pct": sg.get("fan_pct"),
            "vram_total_mb": vram_total,
            "vram_used_mb": vram_used,
            # 数据来源标注（诊断用，前端只用 temp_src 决定要不要标「SoC」）
            "usage_src": usage_src or sg.get("usage_src") or GPU_USAGE_SRC,
            "temp_src": sg.get("temp_src") or GPU_TEMP_SRC,
            "hist": gpu_hist,
        }, **({"vdec": vdec} if IS_ARM else {})),
        "mem": dict(mem_info(), power=mem_power),
        "disk": disk_power,
        "power": power_obj,
        "power_total": power_total,
        "power_total_src": power_total_src,
        "load": load1,
        "fan_rpm": fan_rpm,
        "fan_src": fan_src,
        # 传感器通道状态：前端不展示，供 /api/sensors 与排障用
        "sensors": {
            "bridge_online": bool(sb.get("bridge_online")),
            "bridge_provider": sb.get("bridge_provider") or "",
            "cpu_temp_src": (sb.get("cpu") or {}).get("temp_src") or "",
            "cpu_power_src": (sb.get("cpu") or {}).get("power_src") or "",
            # LHM 装没装 / 在跑没跑 / Web 服务开没开。bridge_online 为假时，
            # 一看这里就知道是"没装"还是"装了但没勾 Run"。
            "lhm": sb.get("lhm") or {},
        },
        # PPI 胶囊状态灯用（3.45 状态灯统一规矩）：Kodi 侧 PPI 插件最近一次
        # 推送距今秒数；None = 从没推过。前端据此把 ppi 胶囊点绿或红呼吸。
        "ppi_age": (round(time.time() - PPI_STATE["ts"], 1)
                    if PPI_STATE.get("ts") else None),
        "player": (WATCHER.snapshot(client_eps_sig) if WATCHER else dict(PLAYER_IDLE)),
    }


# --------------------------------------------------------------------------
# 设备清单（3.15）：peers.json
# --------------------------------------------------------------------------
# 为什么清单落在采集端、而不是浏览器 localStorage：同一个仪表盘会被手机浏览器、
# App 的 WebView、平板同时打开，清单只有一份才不会各看各的；换了浏览器/清了缓存
# 也不丢。探活仍由前端跑 —— 每条响应本来就带 Access-Control-Allow-Origin:*，
# 网页可以直接跨域打对方的 /api/health，服务端不必代跑（省线程、省超时）。
# 落盘位置与 device_alias.json 同级，打包时随 config.json 一起排除。
PEERS_PATH = data_dir.get("peers.json")
PEERS_MAX = 24                 # 一个家里最多几台，防手滑贴成一百条
SELF_PORT = 8099               # main() 里按真实端口覆写
PEER_PORT_DEFAULT = 8099       # 清单里没写端口时按插件的出厂端口算
_PEERS_LOCK = threading.Lock()
# 清单条目 plat 的取值（4.38 / 4.39）：盒子自己报的是 libreelec / coreelec / linux / windows
# （GET /api/wolmac），手机 App 报的是 /api/health 的 arm / x86 —— 两套写法都认，
# 网页只拿它判「是不是 ARM」（coreelec / arm 关机后叫不醒，不给「唤醒」）。
_PEER_PLATS = ("libreelec", "coreelec", "linux", "windows", "arm", "x86")


def _mac_norm(s):
    """MAC 规整：带分隔符的 12 位十六进制或连续 12 位十六进制 → 大写、冒号分隔；不像 MAC 回空串。"""
    h = re.sub(r"[^0-9A-Fa-f]", "", str(s or ""))
    if len(h) != 12:
        return ""
    return ":".join(h[i:i + 2] for i in range(0, 12, 2)).upper()


def _peer_norm(it):
    """收一条设备 → 规整成 {name, host, port[, mac][, plat]}；host 空就丢，port 非法回 8099。

    4.38：mac / plat 是网络唤醒用的（mac = 那台的网卡地址，plat = libreelec / coreelec …），
    带了且合法才留下；旧版盒子推来的条目没有这两项，照旧只有前三项。"""
    if not isinstance(it, dict):
        return None
    host = str(it.get("host") or "").strip()
    if not host or len(host) > 64:
        return None
    try:
        port = int(it.get("port") or PEER_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = PEER_PORT_DEFAULT
    if port < 1 or port > 65535:
        port = PEER_PORT_DEFAULT
    name = str(it.get("name") or "").strip()[:24]
    out = {"name": name, "host": host, "port": port}
    mac = _mac_norm(it.get("mac"))
    if mac:
        out["mac"] = mac
        plat = str(it.get("plat") or "").strip().lower()
        if plat in _PEER_PLATS:
            out["plat"] = plat
    return out


def peers_load():
    try:
        with open(PEERS_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return []
    raw = data.get("items") if isinstance(data, dict) else data
    out = []
    for it in (raw or []):
        n = _peer_norm(it)
        if n:
            out.append(n)
    return out[:PEERS_MAX]


def peers_save(items):
    tmp = PEERS_PATH + ".tmp"
    try:
        data_dir.ensure()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"items": items[:PEERS_MAX]}, f, ensure_ascii=False, indent=1)
        os.replace(tmp, PEERS_PATH)     # 原子替换，断电不会留半个 JSON
        return True
    except OSError as exc:
        print("[peers] 写入失败: %r" % (exc,), file=sys.stderr)
        return False


def peers_self():
    return {"host": local_ip(), "port": SELF_PORT}


def _peer_key(it):
    return (str(it.get("host") or "").strip().lower(), int(it.get("port") or 0))


def peers_upsert(item, broadcast=True):
    """按 host:port 去重写入（已有则只在带了非空名字时更新名字）。

    broadcast —— 手工新增时把这一条顺手推给清单里其它盒子：三台盒子各存一份
    peers.json，谁先加上都不会出现「在 小主机 加的设备 CoreELEC 盒子 看不见」。
    接收方带 silent=true 再写一次但不再转发，一跳即止，不会来回打。
    4.38：条目带了合法的 mac / plat 时也一并补上（对方没有才补，不覆盖已记的）。
    """
    with _PEERS_LOCK:
        items = peers_load()
        key = _peer_key(item)
        hit = None
        for it in items:
            if _peer_key(it) == key:
                hit = it
                break
        if hit is not None:
            if item.get("name"):
                hit["name"] = item["name"]
            if item.get("mac") and not hit.get("mac"):
                hit["mac"] = item["mac"]
            if item.get("plat") and not hit.get("plat"):
                hit["plat"] = item["plat"]
        else:
            items.append(item)
        peers_save(items)
    if broadcast:
        peers_broadcast(item, items)
    return items


def peers_remove(host, port):
    with _PEERS_LOCK:
        items = [it for it in peers_load()
                 if _peer_key(it) != (str(host or "").strip().lower(), int(port or 0))]
        peers_save(items)
    return items


def _peer_push_one(host, port, body):
    try:
        req = urllib.request.Request(
            "http://%s:%d/api/peers" % (host, port), data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        urllib.request.urlopen(req, timeout=2.5).read()
    except Exception:                               # noqa: BLE001
        pass            # 对方没开机 / 不是同一套插件：静默跳过，本地清单照样是好的


def peers_push(payload, skip=None):
    """把一条 payload 推给清单里除自己（和 skip 那一台）以外的每台。

    3.21：抽出来复用 —— 新增设备推「add + from」，改名推「name」，都是同一个动作。
    """
    me = peers_self()
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    my_key = _peer_key(me)
    for it in peers_load():
        key = _peer_key(it)
        if key == my_key or (skip is not None and key == skip):
            continue
        threading.Thread(target=_peer_push_one, args=(it["host"], it["port"], body),
                         name="peers-push", daemon=True).start()


def peers_publish_name(name):
    """3.21：告诉清单里每一台「我这台现在叫什么」。

    用户在 A 上改了显示名（自定义 / 系统名 / 型号），B 的 device 清单里那条旧名字
    必须跟着变 —— 否则在 B 上看 A 还是旧名，切过去才「变回正常」，就像没保存。
    名字一律取 device_info().name，也就是用户选择裁决之后的结果。
    """
    me = peers_self()
    peers_push({"op": "name", "silent": True, "name": str(name or "")[:24],
                "host": me["host"], "port": me["port"]})


def peers_broadcast(item, items):
    me = peers_self()
    # 3.15 修正：只推「我新加的那一条」是不够的 —— CoreELEC 盒子 收到「ARM 盒子」后仍不知道 小主机 存在。
    # 所以把自己的身份（from）一并带上，接收方顺手把我也记进它的清单。
    try:
        my_name = str((device_info() or {}).get("name") or "")[:24]
    except Exception:                               # noqa: BLE001
        my_name = ""
    payload = {"op": "add", "silent": True, "name": item.get("name") or "",
               "host": item["host"], "port": item["port"],
               "from": {"host": me["host"], "port": me["port"], "name": my_name}}
    peers_push(payload, skip=_peer_key(item))


# --------------------------------------------------------------------------
# 4.38：网络唤醒（WOL）—— 顶栏设备清单里离线那一行行尾的「唤醒」
# --------------------------------------------------------------------------
# 网页 / App 的 WebView 发不了 UDP。想在 测试盒的页面上叫醒清单里的 小主机，由 测试盒 代发
# 魔术包（POST /api/wol）。发包要知道对方的网卡 MAC，来路有三条：
#   ① 页面把 App 清单里早已记着的 MAC 带过来（App 2.6 起 ELEC.devices() 带着每台的
#      mac / plat；用户 2026-12-16：网卡地址早就有记录，不要再让用户填一次）；
#   ② 网页探到它在线时顺手问一次（GET 对方的 /api/wolmac），POST /api/peers op=mac 记下；
#   ③ 手工「添加地址」时后台问一次。
# 4.39 起没有手填表单：哪里都没有 MAC 就回 no_mac，页面只提示一声。
# 每台只记一次；第一次记下时推给其它盒子（旧版盒子把它当一次普通的 silent add，无害），
# 三台盒子的清单照样是同一份。
# 唤醒的主路不是这个接口，而是「点离线那一行切过去」—— App 里切过去就是它自带的离线主页，
# 用户自己按右上角电源键，魔术包由 App 发。
_WOL_PORTS = (9, 7)              # discard / echo，魔术包最常见的两档端口
_WOL_ROUNDS = 3                  # 连发三轮，防单包丢失
_IPV4_RE = re.compile(r"^(\d{1,3}\.){3}\d{1,3}$")


def peers_find(host, port):
    """按 host:port 在清单里找一条，没有回 None。"""
    key = (str(host or "").strip().lower(), int(port or 0))
    for it in peers_load():
        if _peer_key(it) == key:
            return it
    return None


def peers_set_mac(host, port, mac, plat="", name="", broadcast=True):
    """把某台的网卡 MAC（和平台）记进清单；清单里还没有这一条就顺手加上。

    回 (条目或 None, 是否新记下)。MAC 不合法回 (None, False)，什么都不写。
    broadcast：新记下时把 op=mac 推给清单里其它盒子（一跳即止，接收方不再转发）。"""
    mac = _mac_norm(mac)
    host = str(host or "").strip()
    if not mac or not host or len(host) > 64:
        return None, False
    try:
        port = int(port or PEER_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = PEER_PORT_DEFAULT
    plat = str(plat or "").strip().lower()
    key = (host.lower(), port)
    with _PEERS_LOCK:
        items = peers_load()
        hit = None
        for it in items:
            if _peer_key(it) == key:
                hit = it
                break
        fresh = False
        if hit is None:
            hit = {"name": str(name or "").strip()[:24], "host": host, "port": port, "mac": mac}
            if plat in _PEER_PLATS:
                hit["plat"] = plat
            items.append(hit)
            fresh = True
        else:
            if hit.get("mac") != mac:
                hit["mac"] = mac
                fresh = True
            if plat in _PEER_PLATS and not hit.get("plat"):
                hit["plat"] = plat
            if name and not hit.get("name"):
                hit["name"] = str(name).strip()[:24]
        peers_save(items)
    if fresh and broadcast:
        peers_push({"op": "mac", "silent": True, "host": hit["host"], "port": hit["port"],
                    "mac": hit["mac"], "plat": hit.get("plat") or "",
                    "name": hit.get("name") or ""}, skip=key)
    return hit, fresh


def peer_fetch_mac(host, port, timeout=1.5):
    """问那台设备自己（GET /api/wolmac）要网卡 MAC：回 (mac, plat)，问不到回 None。"""
    try:
        port = int(port or PEER_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = PEER_PORT_DEFAULT
    try:
        req = urllib.request.Request(
            "http://%s:%d/api/wolmac" % (host, port), headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            j = json.loads(resp.read(4096).decode("utf-8", "replace") or "{}")
    except Exception:                               # noqa: BLE001
        return None            # 没开机 / 不是同一套插件：静默，交给调用方走下一条来路
    if not isinstance(j, dict):
        return None
    mac = _mac_norm(j.get("mac"))
    if not mac:
        return None
    return mac, str(j.get("platform") or "").strip().lower()


def _peer_learn(host, port, name=""):
    """后台线程：问一台设备要网卡 MAC 并记下（添加设备时调用；对方没开机就静默跳过）。"""
    got = peer_fetch_mac(host, port)
    if got:
        peers_set_mac(host, port, got[0], got[1], name)


def _route_ipv4(h):
    """/proc/net/route 里的 Destination / Mask 是「主机字节序」的十六进制：x86 / ARM 上
    192.0.2.0 写作 000200C0（字节是反的）。按主机字节序还原成 4 个字节，再按网络序读数。"""
    try:
        return int.from_bytes(int(h, 16).to_bytes(4, sys.byteorder), "big")
    except (ValueError, OverflowError):
        return -1


def _wol_addrs(host=""):
    """魔术包要打的地址：受限广播 + 每个网段各自的定向广播 + 目标 IP 单播。

    255.255.255.255 在多网卡的机器上只会从一条默认路由出去，定向广播保证每个
    网段都收到；单播留给跨网段 / 路由器不转广播的情形兜底（只认 IPv4 字面量，
    主机名不去解析 —— 解析卡住会拖住 HTTP 线程）。"""
    out = ["255.255.255.255"]
    try:
        with open("/proc/net/route", "r") as f:
            for line in f.read().splitlines()[1:]:
                p = line.split()
                # Iface Destination Gateway Flags RefCnt Use Metric Mask ...
                if len(p) < 8 or p[0] == "lo":
                    continue
                dst, mask = _route_ipv4(p[1]), _route_ipv4(p[7])
                if mask <= 0 or dst < 0 or (dst & 0xFFFF0000) == 0xA9FE0000:   # 默认路由 / 169.254 链路本地
                    continue
                bc = dst | (~mask & 0xFFFFFFFF)
                out.append("%d.%d.%d.%d" % ((bc >> 24) & 255, (bc >> 16) & 255,
                                            (bc >> 8) & 255, bc & 255))
    except (OSError, ValueError):
        # 没有 /proc/net/route（Windows）：按出口 IP 的 /24 估一个定向广播，估错也无妨
        a = local_ip().split(".")
        if len(a) == 4 and a[0] != "127":
            out.append("%s.%s.%s.255" % (a[0], a[1], a[2]))
    if _IPV4_RE.match(host):
        out.append(host)
    return out


def wol_send(mac, host=""):
    """发魔术包：每个地址 × 两个端口 × 三轮。返回发出去的数据报个数（0 = 一个都没发出去）。"""
    mac = _mac_norm(mac)
    if not mac:
        return 0
    pkt = b"\xff" * 6 + bytes.fromhex(mac.replace(":", "")) * 16
    addrs = _wol_addrs(host)
    sent = 0
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        for _ in range(_WOL_ROUNDS):
            for a in addrs:
                for p in _WOL_PORTS:
                    try:
                        s.sendto(pkt, (a, p))
                        sent += 1
                    except OSError:
                        pass            # 某个网段发不出去（接口没起来）不影响其余地址
            time.sleep(0.12)
    finally:
        s.close()
    return sent


def wol_wake(body):
    """POST /api/wol 的全部逻辑：唤醒清单里的一台，回 {ok, mac, sent} 或 {ok: False, error}。

    页面带了 mac（App 清单 / 盒子清单里已记着的那一个）就用它，连同 plat 一起顺手记进
    清单；没带就先查清单，再问那台设备自己 —— 它其实还开着、只是网页误判成离线的情况也能
    醒过来。error=no_mac：哪里都没有网卡地址（4.39 起页面不再让用户手填，只提示一声）。"""
    body = body if isinstance(body, dict) else {}
    host = str(body.get("host") or "").strip()
    try:
        port = int(body.get("port") or PEER_PORT_DEFAULT)
    except (TypeError, ValueError):
        port = PEER_PORT_DEFAULT
    name = str(body.get("name") or "").strip()[:24]
    mac = _mac_norm(body.get("mac"))
    plat = str(body.get("plat") or "").strip().lower() if mac else ""
    if not mac and host:
        it = peers_find(host, port)
        if it:
            mac, plat = it.get("mac") or "", it.get("plat") or ""
        if not mac:
            got = peer_fetch_mac(host, port)
            if got:
                mac, plat = got
    if not mac:
        return {"ok": False, "error": "no_mac"}
    if host:
        peers_set_mac(host, port, mac, plat, name)
    sent = wol_send(mac, host)
    if not sent:
        return {"ok": False, "error": "send_failed"}
    return {"ok": True, "mac": mac, "sent": sent}


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
# 静态文件缓存：path -> ((mtime, size), bytes)。仪表盘页面是单文件 ~190KB，
# 每开一个客户端就要整读一次磁盘；按住 mtime 失效不改变「改完刷新即生效」。
_FILE_CACHE = {}
_FILE_CACHE_LOCK = threading.Lock()


class _QuietServer(ThreadingHTTPServer):
    """静默处理客户端断开：手机切后台/锁屏时大量 ConnectionReset，
    默认实现会把整段 traceback 扔到 stderr（Kodi 里就是一片 error），这里只忽略。"""

    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
            return
        if exc is not None and "远程主机强迫关闭" in str(exc):
            return
        ThreadingHTTPServer.handle_error(self, request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "%s/%s" % (APP_NAME, VERSION)
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass   # 静默，避免每秒刷屏写坏 SD 卡 / 塞满 journal

    def _headers(self, code, ctype, length):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

    def _send_json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._headers(code, "application/json; charset=utf-8", len(body))
        self.wfile.write(body)

    def _send_file(self, path, ctype="text/html; charset=utf-8"):
        # 仪表盘是 ~190KB 的单文件，每次刷新都从磁盘整读一遍。按 mtime+size
        # 缓存：文件没改就直接发内存里的副本，改了立刻落到新副本（仍满足
        # 「改完刷新即生效」）。只缓存 index.html 这一级的小文件，不碰海报。
        try:
            st = os.stat(path)
        except OSError:
            self._send_json({"ok": False, "error": "file not found", "path": path}, 404)
            return
        stamp = (st.st_mtime, st.st_size)
        with _FILE_CACHE_LOCK:
            hit = _FILE_CACHE.get(path)
        if hit and hit[0] == stamp:
            body = hit[1]
        else:
            try:
                with open(path, "rb") as f:
                    body = f.read()
            except (OSError, IOError):
                self._send_json({"ok": False, "error": "file not found", "path": path}, 404)
                return
            with _FILE_CACHE_LOCK:
                if len(_FILE_CACHE) > 8:
                    _FILE_CACHE.clear()
                _FILE_CACHE[path] = (stamp, body)
        if path.endswith("index.html"):
            # 3.20：页面要能说出「自己」是哪个版本 —— 发送时把占位符换成 VERSION。
            # 手机若还缓存着旧页面，顶栏显示的就是旧版本号（标红），前端据此自动重载；
            # 原来那里显示的是 /api/metrics 的 v（服务端版本），页面旧了也照样显示新版本。
            body = body.replace(b"__ELEC_VER__", VERSION.encode("ascii"))
        self._send_bytes(body, ctype)

    def _send_bytes(self, body, ctype, code=200):
        self._headers(code, ctype, len(body))
        self.wfile.write(body)

    def _serve_poster(self, key):
        # 音乐：固定通用封面，任何情况下都不会空白
        if key == "music":
            self._send_bytes(MUSIC_COVER, "image/svg+xml; charset=utf-8")
            return
        if not key or WATCHER is None:
            self._send_json({"ok": False, "error": "no poster"}, 404)
            return
        item = WATCHER._cache_get(key)
        if not item:
            self._send_json({"ok": False, "error": "poster expired"}, 404)
            return
        data, ctype = item
        self._send_bytes(data, ctype)

    def do_GET(self):
        parts = urlsplit(self.path)
        path = parts.path
        try:
            if path in ("/", "/index.html"):
                self._send_file(os.path.join(WEB_DIR, "index.html"))
            elif path == "/api/metrics":
                # 4.18：客户端带上次的 eps 列表签名，列表没变就不重复下发 80KB
                esig = urllib.parse.parse_qs(parts.query).get("esig", [""])[0]
                self._send_json(build_snapshot(esig))
            elif path == "/api/marker":
                # 4.41：轻量片头/片尾提示状态，给电视端 Kodi OSD 轮询用（不下发整份 metrics）
                mk = None
                if WATCHER is not None:
                    try:
                        with WATCHER.lock:
                            cur = WATCHER.state.get("mk")
                            if isinstance(cur, dict) and cur:
                                mk = dict(cur)
                    except Exception:            # noqa: BLE001
                        mk = None
                self._send_json({"ok": True, "mk": mk})
            elif path == "/api/marks":
                # 4.35：整份片头/片尾标记（给 peers 里的其它盒子拉取 / 同步）
                self._send_json({"ok": True, "marks": markers_load(),
                                 "here": peers_self(), "v": VERSION})
            elif path == "/api/player-pos":
                # 4.17 动态歌词实时定位：轻量、亚秒精度，前端 200ms 轮询专用
                try:
                    self._send_json(player_position_live())
                except Exception as exc:            # noqa: BLE001
                    self._send_json({"ok": False, "active": False}, 200)
            elif path == "/api/ppi":
                self._send_json(ppi_payload())
            elif path == "/api/system":
                # 4.33：顶栏「系统信息」面板 —— 全量硬件清单，30 秒缓存
                force = "force=1" in parts.query
                self._send_json(system_inventory(force=force))
            elif path == "/api/health":
                # 3.60：plat = arm/x86 —— App 离线主页的电源键按平台分流
                #（x86 直接 WOL 唤醒；ARM 不可网络唤醒，只提示）。探活成功时
                # App 会把平台缓存进本地设备清单，关机后也判得出。
                self._send_json({"ok": True, "app": APP_NAME, "v": VERSION,
                                 "plat": "arm" if IS_ARM else "x86"})
            elif path == "/api/device/name":
                # 顶栏设备名当前状态：mode=auto|host|custom，custom 是用户起的名字
                mode, custom = device_alias()
                self._send_json({"ok": True, "mode": mode, "custom": custom,
                                 "device": device_info()})
            elif path == "/api/power":
                # 顶栏电源键：能不能用 + BIOS 提示是否已经给过（只提示一次）
                self._send_json(_power_status())
            elif path == "/api/wolmac":
                # 3.15：App 的唤醒地址 —— 这台盒子的网卡 MAC，第一次连上时取一次存起来
                mac, ifc = nic_mac()
                self._send_json({"ok": bool(mac), "mac": mac, "iface": ifc,
                                 "platform": PLATFORM})
            elif path == "/api/peers":
                # 3.15：已添加的设备清单 —— 网页与 App 共用这一份（落盘 peers.json）
                self._send_json({"ok": True, "here": peers_self(), "items": peers_load()})
            elif path == "/api/sensors":
                # 传感器通道明细：哪条通、哪条不通、原始槽位是什么，排障用
                if SENSORS is None:
                    self._send_json({"ok": False, "plat": PLATFORM,
                                     "error": "传感器模块不可用（非 Windows）"})
                else:
                    try:
                        self._send_json({"ok": True, "plat": PLATFORM,
                                         "detail": SENSORS.diag()})
                    except Exception as exc:               # noqa: BLE001
                        self._send_json({"ok": False, "error": repr(exc)[:200]}, 500)
            elif path == "/api/poster":
                key = urllib.parse.parse_qs(parts.query).get("k", [""])[0]
                self._serve_poster(key)
            elif path == "/api/lyrics":
                # 4.14：动态歌词。严格只用「文件名」——title 前端传的是 p.title，
                # 而 song 分支已把它换成实际文件名（不是 ID3 内嵌名）。duration
                # 参与精确匹配，防止同名不同版本串台。模块缺失/异常都返回 ok=False，
                # 绝不影响播放器主流程。
                if lyrics is None:
                    self._send_json({"ok": False, "reason": "module-unavailable", "lines": []}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                title = (q.get("title") or [""])[0]
                try:
                    duration = int(float((q.get("duration") or ["0"])[0] or 0))
                except (TypeError, ValueError):
                    duration = 0
                try:
                    self._send_json(lyrics.fetch(title, duration), 200)
                except Exception as exc:          # noqa: BLE001
                    print("[warn] lyrics: %r" % (exc,), file=sys.stderr)
                    self._send_json({"ok": False, "reason": "error", "lines": []}, 200)
            elif path == "/api/lyrics/search":
                # 4.15：手动搜索歌词（用户发现歌词不对时按歌名搜）。
                if lyrics is None:
                    self._send_json({"ok": False, "reason": "module-unavailable", "items": []}, 200)
                    return
                q2 = urllib.parse.parse_qs(parts.query)
                kw = (q2.get("kw") or [""])[0]
                try:
                    s_dur = int(float((q2.get("duration") or ["0"])[0] or 0))
                except (TypeError, ValueError):
                    s_dur = 0
                try:
                    self._send_json(lyrics.search(kw, s_dur), 200)
                except Exception as exc:          # noqa: BLE001
                    print("[warn] lyrics search: %r" % (exc,), file=sys.stderr)
                    self._send_json({"ok": False, "reason": "error", "items": []}, 200)
            elif path == "/api/lyrics/pick":
                # 4.15：点选搜索结果后按 id 取全文歌词，并覆写当前文件缓存。
                if lyrics is None:
                    self._send_json({"ok": False, "reason": "module-unavailable", "lines": []}, 200)
                    return
                q3 = urllib.parse.parse_qs(parts.query)
                lyric_id = (q3.get("id") or [""])[0]
                pick_title = (q3.get("title") or [""])[0]
                try:
                    pick_dur = int(float((q3.get("duration") or ["0"])[0] or 0))
                except (TypeError, ValueError):
                    pick_dur = 0
                try:
                    self._send_json(lyrics.pick(lyric_id, pick_title, pick_dur), 200)
                except Exception as exc:          # noqa: BLE001
                    print("[warn] lyrics pick: %r" % (exc,), file=sys.stderr)
                    self._send_json({"ok": False, "reason": "error", "lines": []}, 200)
            elif path == "/api/poster/candidates":
                if WATCHER is None:
                    self._send_json({"ok": False, "error": "服务未就绪"}, 503)
                else:
                    self._send_json(WATCHER.offer())
            elif path == "/api/pan/list":
                q = urllib.parse.parse_qs(parts.query)
                parent = (q.get("parent") or [""])[0]
                try:
                    self._send_json(pan_list(parent))
                except Exception as exc:      # noqa: BLE001
                    self._send_json({"ok": False, "error": _pan_list_error(str(exc))}, 502)
            elif path == "/api/pan/search":
                # 轮询接口：只读任务状态，不在这里发起遍历
                q = urllib.parse.parse_qs(parts.query)
                job = (q.get("job") or [""])[0]
                if not job:
                    self._send_json({"ok": False, "error": "缺少搜索任务号"}, 400)
                else:
                    self._send_json(pan_search_status(job))
            elif path == "/api/xiaoai/candidates":
                # 3.38：电视端候选列表。采集进程与 Kodi 里的 plugin 入口可能是两处部署、
                # 不在同一目录（小主机：systemd 的 /storage/elec-monitor + addon），plugin 那边
                # 本地读不到文件时，由这里按采集进程自己的路径读出来交给它。
                q = urllib.parse.parse_qs(parts.query)
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                else:
                    self._send_json(xiaoi.candidates((q.get("sid") or [""])[0]))
            elif path == "/api/xiaoai":
                # 3.23：小爱同学（语音控制）的总视图。前端只认这一份 JSON ——
                # 登录、设备、开关、前缀、指令表全在里面，页面不需要知道细节。
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                else:
                    try:
                        self._send_json(xiaoi.status())
                    except Exception as exc:          # noqa: BLE001
                        self._send_json({"ok": False, "error": str(exc)[:200]}, 200)
            elif path == "/api/xiaoai/qr":
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                else:
                    try:
                        self._send_json(xiaoi.qr_new())
                    except xiaoi.XiaoAiError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 200)
            elif path == "/api/xiaoai/qr/status":
                q = urllib.parse.parse_qs(parts.query)
                if xiaoi is None:
                    self._send_json({"status": "error", "message": "模块未加载"}, 200)
                else:
                    self._send_json(xiaoi.qr_status((q.get("lp") or [""])[0]))
            elif path == "/api/xiaoai/devices":
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                else:
                    try:
                        # 3.25：真去云端读一次并落盘（面板「读取设备」走这里）
                        lst = xiaoi.devices()
                        self._send_json({"ok": True, "devices": lst,
                                         "device": (xiaoi.status() or {}).get("device") or {}})
                    except (xiaoi.XiaoAiError, OSError) as exc:
                        self._send_json({"ok": False, "error": str(exc)[:200]}, 200)
            elif path == "/api/115/status":
                if pan115 is None:
                    self._send_json({"ok": False, "online": False, "logged_in": False,
                                     "error": "115 网盘模块未加载"}, 200)
                else:
                    q = urllib.parse.parse_qs(parts.query)
                    fresh = (q.get("fresh") or [""])[0] in ("1", "true")
                    self._send_json(pan115.status(fresh=fresh))
            elif path == "/api/115/cookie":
                # 面板右上角「复制 Cookie」用：只回插件自己手里的那份凭证
                if pan115 is None:
                    self._send_json({"ok": False, "error": "115 网盘模块未加载"}, 200)
                else:
                    try:
                        self._send_json(pan115.cookie_export())
                    except pan115.PanError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 200)
            elif path == "/api/115/qr":
                if pan115 is None:
                    self._send_json({"ok": False, "error": "115 网盘模块未加载"}, 503)
                else:
                    q = urllib.parse.parse_qs(parts.query)
                    try:
                        self._send_json(pan115.qr_new((q.get("client_type") or ["alipaymini"])[0]))
                    except pan115.PanError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 502)
            elif path == "/api/115/qr/status":
                if pan115 is None:
                    self._send_json({"ok": False, "error": "115 网盘模块未加载"}, 503)
                else:
                    q = urllib.parse.parse_qs(parts.query)
                    try:
                        self._send_json(pan115.qr_status((q.get("key") or [""])[0]))
                    except pan115.PanError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 502)
            elif path == "/api/115/client_types":
                if pan115 is None:
                    self._send_json({"ok": False, "error": "115 网盘模块未加载"}, 503)
                else:
                    self._send_json(pan115.client_types())
            elif path == "/api/emby/img":
                # 3.45：海报/背景本地缓存代理 —— 前端所有图都走这里，不直连 Emby
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 503)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    data = emby_client.image(
                        (q.get("item") or [""])[0], (q.get("tag") or [""])[0],
                        (q.get("t") or ["Primary"])[0], (q.get("w") or ["300"])[0])
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                self.wfile.write(data)
            elif path == "/api/emby/status":
                if emby_client is None:
                    self._send_json({"ok": False, "logged_in": False,
                                     "error": "Emby 模块未加载"}, 200)
                else:
                    self._send_json(emby_client.status())
            elif path == "/api/emby/sync/state":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                else:
                    self._send_json(emby_client.sync_state())
            elif path == "/api/emby/home":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                else:
                    # 3.56：fresh=1（下拉刷新）→ 现拉服务器重建，不再回旧缓存
                    _q = urllib.parse.parse_qs(parts.query)
                    self._send_json(emby_client.home(
                        fresh=_q.get("fresh", ["0"])[0] in ("1", "true")))
            elif path == "/api/emby/live":
                # 3.56：继续观看实时进度（Resume + 正在播放会话），窗口定时轮询
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                else:
                    # 4.10：与兄弟端点同样包 try→502（未配置 / 服务器重启 / token
                    # 失效不再往外抛，前端每 20s 一轮的轮询不再炸出堆栈）
                    try:
                        self._send_json(emby_client.live())
                    except Exception as exc:          # noqa: BLE001
                        self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/emby/lib":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    self._send_json(emby_client.lib_page(
                        (q.get("id") or [""])[0],
                        int((q.get("start") or ["0"])[0] or 0),
                        int((q.get("limit") or ["60"])[0] or 60),
                        (q.get("sort") or ["SortName"])[0],
                        (q.get("order") or ["Ascending"])[0],
                        (q.get("types") or [""])[0],
                        search=(q.get("search") or [""])[0][:60],
                        filt=(q.get("filt") or [""])[0]))
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/emby/item":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    self._send_json(emby_client.item_detail(
                        (q.get("id") or [""])[0],
                        fresh=(q.get("fresh") or [""])[0] in ("1", "true")))
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/emby/seasons":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    self._send_json(emby_client.seasons((q.get("series") or [""])[0]))
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/emby/search":
                # 3.50：顶栏全局搜索（电影/剧/集 混排）
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    self._send_json(emby_client.search((q.get("q") or [""])[0]))
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/emby/episodes":
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 200)
                    return
                q = urllib.parse.parse_qs(parts.query)
                try:
                    self._send_json(emby_client.episodes(
                        (q.get("series") or [""])[0], (q.get("season") or [""])[0]))
                except Exception as exc:              # noqa: BLE001
                    self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
            elif path == "/api/queue":
                if WATCHER is None:
                    self._send_json({"ok": False, "error": "not ready"}, 503)
                else:
                    try:
                        self._send_json(WATCHER.queue())
                    except KodiError as exc:
                        self._send_json({"ok": False, "error": str(exc)}, 502)
            elif path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
            else:
                self._send_json({"ok": False, "error": "not found"}, 404)
        except (BrokenPipeError, ConnectionResetError):
            pass   # 手机锁屏/切后台断连是常态

    def do_POST(self):
        path = urlsplit(self.path).path
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n > 0 else b""
            try:
                body = json.loads(raw.decode("utf-8", "replace") or "{}")
            except ValueError:
                body = {}
            if path == "/api/ppi":
                # 只接受本机推送（Kodi 侧的 service.py 每 0.5s 一次）
                if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    self._send_json({"ok": False, "error": "forbidden"}, 403)
                    return
                ppi_store(body)
                self._send_json({"ok": True})
                return
            if path == "/api/avstart":
                # 4.25：Kodi 进程内 service.py 的 xbmc.Player.onAVStarted 回调打这里
                # ——出画面瞬间设默认轨，无 1s 轮询延迟。只接受本机；playerid
                # 由 Kodi 回调给出，_on_avstart 内部取 item + sig 去重 + 起线程。
                if self.client_address[0] not in ("127.0.0.1", "::1", "::ffff:127.0.0.1"):
                    self._send_json({"ok": False, "error": "forbidden"}, 403)
                    return
                if WATCHER is None:
                    self._send_json({"ok": False, "error": "服务未就绪"}, 503)
                    return
                try:
                    pid = int(body.get("playerid"))
                except (TypeError, ValueError):
                    self._send_json({"ok": False, "error": "bad playerid"}, 400)
                    return
                WATCHER._on_avstart(pid)
                self._send_json({"ok": True})
                return
            if path == "/api/poster/refresh":
                if WATCHER is None:
                    self._send_json({"ok": False, "error": "服务未就绪"}, 503)
                    return
                self._send_json(WATCHER.force_refresh())
                return
            if path == "/api/poster/apply":
                if WATCHER is None:
                    self._send_json({"ok": False, "error": "服务未就绪"}, 503)
                    return
                self._send_json(WATCHER.apply_offer(body.get("token"), body.get("index")))
                return
            if path.startswith("/api/115/"):
                if pan115 is None:
                    self._send_json({"ok": False, "error": "115 网盘模块未加载"}, 503)
                    return
                try:
                    if path == "/api/115/login":
                        self._send_json(pan115.login_cookie(body.get("cookie")))
                    elif path == "/api/115/logout":
                        self._send_json(pan115.logout())
                    elif path == "/api/115/client_type":
                        self._send_json(pan115.set_client_type(body.get("client_type")))
                    else:
                        self._send_json({"ok": False, "error": "not found"}, 404)
                except pan115.PanError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 502)
                return
            if path.startswith("/api/emby/"):
                # Emby 写操作（同步/播放/收藏/已看/配置）。播放只推条目给
                # Emby for Kodi Next Gen，由盒子自己起播；api_key 不出后端。
                if emby_client is None:
                    self._send_json({"ok": False, "error": "Emby 模块未加载"}, 503)
                    return
                if path == "/api/emby/sync":
                    self._send_json(emby_client.sync())
                elif path == "/api/emby/play":
                    try:
                        mid = body.get("id") or ""
                        if not mid:
                            raise ValueError("缺少媒体 id")
                        # 3.47：系列（BoxSet）本身不可播 —— 解析成里面第一部
                        mid = emby_client.play_target(mid)
                        meta = emby_client.play_meta(mid)
                        # 4.37 新规则：插件不拼 stream URL、不直接给 Kodi 路径，
                        # 只把「要播哪一条」交给盒子上已安装的 Emby for Kodi
                        # Next Gen，由 Emby Next Gen 自己解析媒体并起播（ISO 等
                        # 盒子能播的格式全部交给它）；进度也由 Emby Next Gen 自己
                        # 上报 Emby，本插件不重复 Start/Progress/Stopped。
                        target = emby_client.emby_gen_target()
                        if not target.get("ok"):
                            raise ValueError(target.get("error") or "找不到 Emby Next Gen")
                        gen_sid = str(target.get("server_id") or "")
                        psid = uuid.uuid4().hex
                        if WATCHER is not None:
                            WATCHER._last_open_ts = time.time()
                            with WATCHER.lock:
                                WATCHER._pl_gen += 1
                                WATCHER._ctx = None
                            WATCHER.emby_play_begin(mid, psid, gen_sid=gen_sid)
                        # 方案A：已标记片头的剧集，优先用 Kodi 库 episodeid 直接带
                        # options.resume 起播，起播前就落到片头结束点，不输出片头首帧；
                        # 仍由 Emby Next Gen 接管进度上报（实测会正常回传 Emby）。
                        # 没有标记 / 未同步到 Kodi 库时，仍走 Emby Gen 推送原链路。
                        direct_kid = 0
                        direct_intro = 0
                        if str(meta.get("type") or "").lower() == "episode":
                            try:
                                kmap = emby_client.emby_gen_kodi_map(
                                    gen_sid, [mid], "Episode") or {}
                                direct_kid = int(kmap.get(str(mid)) or 0)
                            except Exception:          # noqa: BLE001
                                direct_kid = 0
                            if direct_kid:
                                direct_intro = marker_intro_for_open(
                                    "", meta.get("name") or "",
                                    season=meta.get("season"),
                                    episode=meta.get("episode"),
                                    showtitle=meta.get("series_name") or "")
                        direct_ok = False
                        if WATCHER is not None:
                            # ARM(CoreELEC/Amlogic)：先停播并等显示模式回界面，
                            # 再直接起播/推送下一集，避免 DV 二次切模式黑一下。
                            WATCHER._arm_prepare_switch()
                        if direct_kid and direct_intro >= MARKER_MIN_INTRO:
                            try:
                                kodi_call("Player.Open", {
                                    "item": {"episodeid": direct_kid},
                                    "options": marker_resume_value(direct_intro),
                                })
                                direct_ok = True
                                res = {"ok": True}
                                print("[emby] 起播前跳过片头 → %ds（KodiId %s）"
                                      % (direct_intro, direct_kid))
                            except KodiError:
                                res = emby_client.emby_gen_push(mid, server_id=gen_sid)
                        else:
                            res = emby_client.emby_gen_push(mid, server_id=gen_sid)
                        if not res.get("ok"):
                            if WATCHER is not None:
                                WATCHER._emby_clear()
                            raise ValueError(res.get("error") or "Emby Next Gen 推送失败")
                        # 3.53：单集推送 → 建整季播放上下文 + 后台补队列
                        # （待看列表 / 上一部 / 下一部 / 播完自动接下一集）。
                        # 4.37：队列后续集按 Emby Next Gen 的 KodiId 入队，由它自己起播。
                        if WATCHER is not None and \
                                str(meta.get("type") or "").lower() == "episode":
                            WATCHER._emby_ctx_begin(meta, mid, psid, gen_sid)
                        self._send_json({"ok": True, "mode": "emby_gen",
                                         "direct": direct_ok,
                                         "start_at": direct_intro if direct_ok else 0})
                    except (KodiError, ValueError) as exc:
                        self._send_json({"ok": False, "error": str(exc)[:200]}, 502)
                    except Exception as exc:          # noqa: BLE001
                        self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
                elif path == "/api/emby/action":
                    try:
                        act = body.get("action") or ""
                        mid = body.get("id") or ""
                        if act == "played":
                            self._send_json(emby_client.set_played(mid, True))
                        elif act == "unplayed":
                            self._send_json(emby_client.set_played(mid, False))
                        elif act == "favorite":
                            self._send_json(emby_client.set_favorite(mid, True))
                        elif act == "unfavorite":
                            self._send_json(emby_client.set_favorite(mid, False))
                        else:
                            self._send_json({"ok": False, "error": "未知动作"}, 400)
                    except Exception as exc:          # noqa: BLE001
                        self._send_json({"ok": False, "error": repr(exc)[:150]}, 502)
                elif path == "/api/emby/config":
                    try:
                        self._send_json(emby_client.set_server(
                            body.get("server"), body.get("token"),
                            body.get("user_id"), body.get("user") or ""))
                    except (ValueError, OSError) as exc:
                        self._send_json({"ok": False, "error": str(exc)[:200]}, 400)
                elif path == "/api/emby/login":
                    # 3.63：账号密码登录（新装机没凭据时页面登录框用）
                    try:
                        self._send_json(emby_client.login(
                            body.get("server"), body.get("username"),
                            body.get("password")))
                    except (ValueError, OSError) as exc:
                        self._send_json({"ok": False, "error": str(exc)[:200]}, 200)
                else:
                    self._send_json({"ok": False, "error": "not found"}, 404)
                return
            if path == "/api/xiaoai/login":
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                    return
                try:
                    self._send_json(xiaoi.login_cookie(body.get("cookie")))
                except xiaoi.XiaoAiError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 200)
                except (OSError, ValueError) as exc:
                    self._send_json({"ok": False, "error": "登录失败：%s" % (exc,)}, 200)
                return
            if path == "/api/xiaoai/logout":
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                    return
                self._send_json(xiaoi.logout())
                return
            if path == "/api/xiaoai/config":
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                    return
                try:
                    self._send_json(xiaoi.save_config(body))
                except xiaoi.XiaoAiError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 200)
                return
            if path == "/api/xiaoai/test":
                # 面板里「说一句试试」：走和真实语音完全相同的一条链路
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                    return
                try:
                    self._send_json(xiaoi.test(body.get("query")))
                except xiaoi.XiaoAiError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 200)
                return
            if path == "/api/xiaoai/inject":
                # 3.26 排障：把一句话当成「刚说完」交给轮询线程 —— 与真语音同一条
                # 路（拉取 → 匹配 → 去重 → 动作 → 播报），用来区分「没听到」和「没匹配」
                if xiaoi is None:
                    self._send_json({"ok": False, "error": "小爱同学模块未加载"}, 200)
                    return
                try:
                    self._send_json(xiaoi.inject(body.get("query")))
                except xiaoi.XiaoAiError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, 200)
                return
            if path == "/api/device/name":
                # 切换显示方式 / 保存自定义名 / 删除自定义名（clear=true）
                ok, err = save_device_alias(body.get("mode"),
                                            body.get("custom") or "",
                                            bool(body.get("clear")))
                if not ok:
                    self._send_json({"ok": False, "error": err}, 400)
                    return
                sync_device_into_profile()      # 让 PPI 下次加载也是同一个名字
                mode, custom = device_alias()
                info = device_info()
                # 3.21：把新名字推给清单里每一台 —— 它们各自的设备清单跟着改，
                # 否则在别的设备上看这一台还是旧名字（「切过去就变回去」那个 bug）。
                peers_publish_name(info.get("name"))
                self._send_json({"ok": True, "mode": mode, "custom": custom,
                                 "device": info})
                return
            if path == "/api/power":
                # 关机 / 重启（x86 还有休眠）。首次关机必须先把 BIOS 网络唤醒那条提示
                # 给用户看过：没带 bios_ack 就只回 need_notice，绝不在这儿直接关机。
                # ARM 没有 BIOS 可提，它的「叫不醒」警告由前端每次确认时显示。
                if not POWER_SUPPORTED:
                    self._send_json({"ok": False, "error": "本平台不支持电源控制"}, 400)
                    return
                action, err = power_ctl.validate(body, POWER_ACTIONS)
                if err:
                    self._send_json({"ok": False, "error": err}, 400)
                    return
                if action == "shutdown" and not IS_ARM and not power_ctl.notice_done():
                    if not body.get("bios_ack"):
                        self._send_json({"ok": True, "need_notice": True,
                                         "action": action})
                        return
                    power_ctl.mark_notice()
                power_ctl.run(action)
                print("[power] %s 请求来自 %s" % (power_ctl.LABEL.get(action, action),
                                                 self.client_address[0]))
                self._send_json({"ok": True, "action": action, "in": 0.8})
                return
            if path == "/api/wol":
                # 4.38：网络唤醒清单里的某台 —— 网页发不了 UDP，由这台盒子代发魔术包。
                # 与电源键同一档信任（局域网内谁都能按），只多叫醒一台机器。
                res = wol_wake(body)
                if res.get("ok"):
                    print("[wol] 唤醒 %s（%s）请求来自 %s" % (body.get("host"), res["mac"],
                                                             self.client_address[0]))
                self._send_json(res)
                return
            if path == "/api/pan/search":
                # 起一次「当前目录子树内」的搜索任务（异步，前端轮询取结果）
                try:
                    self._send_json(pan_search_start(body.get("parent"), body.get("q"),
                                                     body.get("scope")))
                except Exception as exc:      # noqa: BLE001
                    self._send_json({"ok": False, "error": str(exc)}, 502)
                return
            if path == "/api/peers":
                # 3.15：增 / 删设备。清单是「你家里那几台盒子」，不是本机属性，
                # 所以谁打开哪台都能加；新增那一台会被顺手推给清单里的其它盒子。
                op = str(body.get("op") or "add").strip().lower()
                if op == "name":
                    # 3.21：某台改了显示名。静默更新清单里它的名字（没有就记下来），不转发。
                    peers_upsert({"name": body.get("name"), "host": body.get("host"),
                                  "port": body.get("port")}, broadcast=False)
                    self._send_json({"ok": True, "here": peers_self(),
                                     "items": peers_load()})
                    return
                if op == "mac":
                    # 4.38：记下某台的网卡 MAC —— 网页探到它在线时顺手问来的（GET 对方的
                    # /api/wolmac），或别的盒子第一次记下时推来的（带 silent，不再转发）。
                    # 清单里没有这一条就加上；MAC 不合法回 ok=False，什么都不写。
                    item, _fresh = peers_set_mac(
                        body.get("host"), body.get("port"), body.get("mac"),
                        str(body.get("plat") or ""), body.get("name"),
                        broadcast=not body.get("silent"))
                    self._send_json({"ok": item is not None, "here": peers_self(),
                                     "items": peers_load()})
                    return
                if op == "del":
                    gone = _peer_norm({"host": body.get("host"), "port": body.get("port")})
                    if gone is None:
                        self._send_json({"ok": False, "error": "缺少地址"}, 400)
                        return
                    if _peer_key(gone) == _peer_key(peers_self()):
                        self._send_json({"ok": False, "error": "当前这台不能删"}, 400)
                        return
                    before = peers_load()
                    items = peers_remove(gone["host"], gone["port"])
                    # 4.3（用户 2026-12-07「155 删不掉还显示 IP」）：删除也要同步。
                    # 新增有广播、删除没有 → 其它盒子（和 App 的 mergePeers）会把
                    # 刚删的这台又并回来，网页一刷新它就「复活」，名字还是当年
                    # 并进 App 时填的 IP。skip 被删那台（它不需要知道）；
                    # 接收方 del 分支不转发，一跳即止。
                    if len(items) != len(before):
                        peers_push({"op": "del", "host": gone["host"],
                                    "port": gone["port"]}, skip=_peer_key(gone))
                    self._send_json({"ok": True, "here": peers_self(),
                                     "items": items})
                    return
                item = _peer_norm(body)
                if item is None:
                    self._send_json({"ok": False, "error": "地址格式不对"}, 400)
                    return
                # 别的盒子推过来的（silent）：把「推给我那台」也记进我的清单，
                # 否则新盒子永远学不到对方的存在。一跳即止，不再转发。
                back = _peer_norm(body.get("from") or {})
                if back is not None and _peer_key(back) != _peer_key(peers_self()):
                    peers_upsert(back, broadcast=False)
                if _peer_key(item) == _peer_key(peers_self()):
                    # 加的正好是当前这台：不重复记一条，直接回成功
                    self._send_json({"ok": True, "here": peers_self(), "dup_self": True,
                                     "items": peers_load()})
                    return
                items = peers_upsert(item, broadcast=not body.get("silent"))
                # 4.35：新盒子加入设备清单后马上同步一次片头/片尾标记
                marks_sync_kick()
                # 4.38：手工新加的这一台趁它开着，后台问一次网卡 MAC 记下（见 _peer_learn）。
                # 别的盒子推来的（silent）不问 —— 那边记下 MAC 时会单独推一条 op=mac 过来。
                if not item.get("mac") and not body.get("silent"):
                    threading.Thread(target=_peer_learn, name="peers-mac", daemon=True,
                                     args=(item["host"], item["port"], item.get("name") or "")).start()
                self._send_json({"ok": True, "here": peers_self(), "dup_self": False,
                                 "items": items})
                return
            if path == "/api/marks":
                # 4.35：别的盒子推来的片头/片尾标记；合并后回本机完整数据，
                # 有新内容继续转发给其它盒子（一跳），实现三台最终一致。
                remote = body.get("marks") if isinstance(body, dict) else None
                if not isinstance(remote, dict):
                    self._send_json({"ok": False, "error": "缺少 marks"}, 400)
                    return
                changed, merged = marks_incoming(remote, body.get("from"))
                self._send_json({"ok": True, "changed": bool(changed),
                                 "marks": merged})
                return
            if path == "/api/marker/edit":
                # 4.41：网页/APP 的片头片尾标记管理（改秒数 / 清除 / 恢复提示）
                try:
                    self._send_json(marker_admin_edit(body))
                except Exception as exc:      # noqa: BLE001
                    self._send_json({"ok": False, "error": "保存失败：%s" % exc}, 500)
                return
            if path != "/api/control":
                self._send_json({"ok": False, "error": "not found"}, 404)
                return
            if WATCHER is None:
                self._send_json({"ok": False, "error": "服务未就绪"}, 503)
                return
            action = str(body.get("action") or "").strip()
            try:
                self._send_json(WATCHER.control(action, body))
            except KodiError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 502)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_HEAD(self):
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()


def local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("1.1.1.1", 80))          # 不会真的发包
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def parse_args(argv):
    port = None
    bind = None
    i = 1
    while i < len(argv):
        if argv[i] in ("-p", "--port") and i + 1 < len(argv):
            port = int(argv[i + 1]); i += 2
        elif argv[i] in ("-b", "--bind") and i + 1 < len(argv):
            bind = argv[i + 1]; i += 2
        elif argv[i] in ("-v", "--version"):
            print("%s %s" % (APP_NAME, VERSION)); sys.exit(0)
        else:
            i += 1
    return port, bind


def bootstrap(port=None, bind=None):
    """初始化配置、采样线程、播放监听与 HTTP 服务，返回 httpd（不阻塞）。

    CLI（main）与 Kodi 内嵌托管（start_background）共用同一份初始化，
    避免两套入口在配置、日志、探测顺序上跑偏。
    """
    global SAMPLER, CONF, WATCHER, JUKU_API

    if port is None or bind is None:
        _p, _b = parse_args(sys.argv)
        port = port if port is not None else _p
        bind = bind if bind is not None else _b

    CONF = load_conf()
    _cfg_juku = str(CONF.get("juku_api") or "").strip().rstrip("/")
    if _cfg_juku:
        JUKU_API = _cfg_juku
    if pan115 is not None:
        pan115.set_api(JUKU_API)
        # 115 登录后端：auto（有巨库就用巨库）/ juku / local（自己登）
        pan115.set_mode(CONF.get("pan_backend") or "auto")
        _sp = str(CONF.get("pan_session") or "").strip()
        if _sp:
            pan115.set_session_path(_sp)
    port = port or int(CONF.get("port", 8099))
    bind = bind or CONF.get("bind", "0.0.0.0")
    global SELF_PORT
    SELF_PORT = int(port)          # 设备清单里「当前这台」要按真实端口认

    if sys.version_info < (3, 6):
        raise RuntimeError("需要 Python 3.6+")

    if not os.path.isfile(os.path.join(WEB_DIR, "index.html")):
        print("[warn] 未找到 %s/index.html，只提供 API" % WEB_DIR, file=sys.stderr)

    _model = cpu_model_name()
    if re.search(r"Ryzen", _model):
        platform_hint = "AMD APU"
    elif IS_WIN:
        platform_hint = "x86 PC"
    elif IS_ARM:
        platform_hint = "ARM SoC (%s)" % ARCH
    else:
        platform_hint = "x86 PC"
    print("[%s] %s %s 启动 (平台=%s, 架构=%s)"
          % (APP_NAME, APP_NAME, VERSION, PLATFORM_LABEL, ARCH))
    print("       CPU: %s (%s, %d 核 / %d 线程)"
          % (_model, platform_hint, cpu_cores(), cpu_threads()))
    _gpu_dev = find_gpu_device()
    # Windows 没有 sysfs，占用/显存走 PDH 计数器；启动日志别再说"不可读"
    _gpu_note = _gpu_dev or ("PDH 性能计数器（占用/显存）" if IS_WIN
                             else "无 sysfs 节点（占用率不可读）")
    print("       GPU: %s  @ %s" % (gpu_model_name(_gpu_dev, _model,
                                                  CONF.get("gpu_name", "")),
                                   _gpu_note))

    SAMPLER = Sampler(interval=1.0, smooth=CONF.get("smooth", 0.45), conf=CONF)
    SAMPLER.start()
    print("       CPU 功耗源: %s" % SAMPLER.cpu_power.src_label())
    _d = SAMPLER.disk_power.info()
    _dlabel = _d["type_label"]
    if "×" not in _dlabel:                  # info() 在多盘时已带上「×N」
        _dlabel = "%s ×%d" % (_dlabel, _d["count"])
    print("       硬盘: %s  合计 %.1f W（按工作状态功耗计）"
          % (_dlabel, _d["power"] or 0.0))
    for _it in _d["items"]:
        print("         - %-8s %-14s %4.1f W  %s"
              % (_it["name"], _it["type_label"], _it["power"], _it["model"]))

    _m = SAMPLER.mem_power.info()
    print("       内存: %s  待机 %.1f W / 工作 %.1f W  (来源 %s, 槽位 %s)"
          % (_m["type_label"], _m["idle"] or 0.0, _m["active"] or 0.0,
             _m["src"], _m["slots"] if _m["slots"] else "未知"))
    for _it in _m["items"]:
        print("         - %-12s %s %5d MB %4d MT/s %.2f V  待机 %.2f / 工作 %.2f W  %s"
              % (_it["slot"], _it["type"], _it["mb"], _it["speed"],
                 _it["volt"], _it["idle"], _it["active"], _it["part"]))

    print("       整机功耗传感器探测（实测优先，缺失即降级估算）:")
    for _line in SAMPLER.system_power.scan_summary():
        print(_line)

    WATCHER = PlayerWatcher()
    WATCHER.start()
    # 4.35：片头/片尾标记多盒同步（启动先推一轮，之后定时兜底 + 改动立即推）
    start_marks_sync()
    # 4.22 无感切轨：Kodi 起播事件桥（OnAVStart 即时设轨，消除 1s 轮询延迟）
    threading.Thread(target=_kodi_play_event_bridge,
                     name="deftrack-avstart", daemon=True).start()
    if emby_client is not None:
        # 3.56：设备端手动标记已看/未看 → 回传 Emby（断线自动重连，常驻线程）
        threading.Thread(target=_emby_watched_bridge,
                         name="emby-watch", daemon=True).start()
    try:
        kodi_call("JSONRPC.Ping", timeout=3)
        # 4.5：标明走的是哪条传输（命令桥 = 不依赖网页服务 8080）
        print("       Kodi JSON-RPC 已连接（%s）"
              % ("命令桥 127.0.0.1:%d" % _RPC["bridge"] if _RPC["pref"] == "bridge"
                 else "网页服务 8080"))
    except Exception as exc:
        print("[warn] Kodi JSON-RPC 不可达: %r —— 播放模块将显示空闲" % (exc,),
              file=sys.stderr)

    if pan115 is not None:
        try:
            _binfo = pan115.backend_info()
            if _binfo["backend"] == "juku":
                print("       115 网盘: 使用巨库服务 (%s)" % _binfo["juku_api"])
            else:
                print("       115 网盘: 本地登录（未使用巨库，扫码/Cookie 直连 115）")
        except Exception as exc:              # noqa: BLE001
            print("[warn] 115 后端探测失败: %r" % (exc,), file=sys.stderr)

    if xiaoi is not None:
        # 小爱同学：轮询线程一直挂着，配置里 enabled 才真的有动作。
        # 一打开面板就会尝试接管本机原有会话（没装巨库也不影响）。
        try:
            xiaoi.start()
            _on, _dn, _en = xiaoi.hint()
            print("       小爱同学: %s"
                  % ("已登录（%s）%s" % (_dn or "—", "，已启用" if _en else "，当前停用")
                     if _on else "未登录"))
        except Exception as exc:              # noqa: BLE001
            print("[warn] 小爱同学初始化失败: %r" % (exc,), file=sys.stderr)

    httpd = _QuietServer((bind, port), Handler)
    print("       监听 http://%s:%d  (本机 IP %s)" % (bind, port, local_ip()))
    print("       手机访问: http://%s:%d/" % (local_ip(), port))
    sys.stdout.flush()
    return httpd


_HTTPD = None
_HTTP_THREAD = None
_HTTP_ERR = ""


def _serve_forever(httpd):
    """服务循环：异常退出时留下原因，供宿主（Kodi）看门狗判断与重启。"""
    global _HTTP_ERR
    try:
        httpd.serve_forever(poll_interval=0.5)
    except BaseException as exc:                 # noqa: BLE001
        _HTTP_ERR = repr(exc)
        print("[warn] HTTP 服务退出: %r" % (exc,), file=sys.stderr)
        raise


def http_alive():
    """HTTP 服务是否仍在跑（宿主进程内托管时用来自检/自愈）。"""
    t = _HTTP_THREAD
    return bool(t is not None and t.is_alive() and _HTTPD is not None)


def http_last_error():
    return _HTTP_ERR


def start_background(port=None, bind=None):
    """非阻塞启动，返回 httpd。

    给「宿主进程内托管」用（Kodi for Windows 没有可 spawn 的 python.exe，
    只能把采集与 HTTP 服务跑在插件自己的解释器里）。
    """
    global _HTTPD, _HTTP_THREAD, _HTTP_ERR
    if _HTTPD is not None and http_alive():
        return _HTTPD
    _HTTPD = None                       # 上一份已经死了：重建
    httpd = bootstrap(port, bind)
    t = threading.Thread(target=_serve_forever, args=(httpd,), name="http-server")
    t.daemon = True
    t.start()
    _HTTP_THREAD = t
    _HTTP_ERR = ""
    _HTTPD = httpd
    return httpd


def stop_background():
    """关掉 start_background 起的服务（幂等）。"""
    global _HTTPD, _HTTP_THREAD
    httpd, _HTTPD = _HTTPD, None
    _HTTP_THREAD = None
    if httpd is None:
        return
    try:
        httpd.shutdown()
    except Exception:                          # noqa: BLE001
        pass
    try:
        httpd.server_close()
    except Exception:                          # noqa: BLE001
        pass


def main():
    httpd = bootstrap()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
