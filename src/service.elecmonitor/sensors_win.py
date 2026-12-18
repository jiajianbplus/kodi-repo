# -*- coding: utf-8 -*-
"""Windows 传感器采集（零配置、零提权、只读）。

背景
----
Kodi 内嵌的 Python 在 Windows 上没有 psutil，也没有 /proc；CPU 温度、风扇转速、
CPU 封装功耗这三项在用户态没有任何通用接口——它们要么读 MSR、要么直接访问
Super I/O 芯片端口，都要求 ring0（AIDA64 / HWiNFO / LibreHardwareMonitor 全是
靠一个内核驱动在做这件事）。插件不允许弹 UAC、不装驱动，所以这三项**不硬凑**。

本模块负责的是「不需要任何额外软件就能拿到」的部分，以及「用户恰好装了某个
传感器程序时，顺手复用它的读数」。三条通道各自独立降级：

  1. PDH 性能计数器  —— GPU 引擎占用率、GPU 专用显存，以及 ACPI 热区温度。
                        系统自带，任何显卡 / 主板都有。热区到底是不是真温度取决于
                        主板固件，所以本模块做活体检测：读数从不变化的热区一律不用。
  2. 厂商 DLL        —— NVIDIA: nvml.dll（随驱动安装，System32 下）
                        AMD:    atiadlxx.dll（随驱动安装，ADL2 PMLog）
                        取 GPU 温度 / 功耗 / 风扇百分比。
  3. 被动侧车        —— 若 LibreHardwareMonitor 的 Remote Web Server 或
                        AIDA64 的共享内存**已经开着**，直接读它们的输出，
                        从而拿到 CPU 温度 / 风扇转速。用户什么都不用配；
                        没装就是没有，字段为 None，绝不编造。

设计约束
--------
* 只用标准库（ctypes / winreg / urllib / json），不引入任何第三方包；
* 任何一项失败都只让对应字段为 None，绝不抛异常给采样线程；
* 每个字段都带 *_src，标明数据来自哪条通道，供诊断面板如实展示；
* 不写注册表、不改系统设置、不下载任何东西。

自测
----
    python sensors_win.py             # 打印一次 bundle（JSON）
    python sensors_win.py --loop 5    # 连采 5 次看稳定性
    python sensors_win.py --diag      # 打印各通道的探测明细
"""

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.request

IS_WIN = (os.name == "nt")

# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------


def _u32(v):
    """HRESULT / PDH_STATUS 在 ctypes 里是有符号 int，统一按无符号比较。

    踩过的坑：PdhGetFormattedCounterArrayW 的 PDH_MORE_DATA = 0x800007D2，
    按有符号比是负数，会把「缓冲区不够」误判成「计数器不存在」。
    """
    return v & 0xFFFFFFFF


def _ok(v):
    return _u32(v) == 0


def _num(text):
    """从 "47.0 °C" / "1,820 RPM" 这类字符串里取出数字。"""
    try:
        return float(str(text).split()[0].replace(",", "."))
    except Exception:                                  # noqa: BLE001
        return None


def _unit(text):
    low = str(text).lower()
    if "°c" in low or low.endswith(" c"):
        return "c"
    if "rpm" in low:
        return "rpm"
    if "mhz" in low:
        return "mhz"
    if "ghz" in low:
        return "ghz"
    if low.endswith("w"):
        return "w"
    if "%" in low:
        return "pct"
    return ""


# --------------------------------------------------------------------------
# 通道 1：PDH 性能计数器（常驻查询）
#
# 关键点：速率型计数器（Utilization Percentage）需要两次 Collect 才有值。
# 早期原型每次调用都 PdhOpenQuery + 两次采样 + 间隔 800ms，单次耗时 939ms，
# 直接放进 1Hz 采样线程会把线程拖死。正式版改成「查询句柄常驻、每 tick 只
# Collect 一次」，单次开销降到 1ms 量级。
# --------------------------------------------------------------------------
class _PdhFmtValue(ctypes.Structure):
    # PDH_FMT_COUNTERVALUE 是 union，按最大成员（double / LONGLONG）对齐
    _fields_ = [("CStatus", wt.DWORD), ("doubleValue", ctypes.c_double)]


class _PdhFmtItem(ctypes.Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _PdhFmtValue)]


PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2


class _PdhCounter(object):
    """一路计数器 = 一个查询句柄（PdhCollectQueryData 是按查询走的）。"""

    def __init__(self, lib, path):
        self.lib = lib
        self.path = path
        self.query = ctypes.c_void_p()
        self.counter = ctypes.c_void_p()
        self.err = ""
        self.primed = False
        rc = lib.PdhOpenQueryW(None, 0, ctypes.byref(self.query))
        if not _ok(rc):
            self.err = "PdhOpenQueryW rc=%#x" % _u32(rc)
            return
        # PdhAddEnglishCounterW：中文系统上计数器名不会本地化，必须用这个版本
        rc = lib.PdhAddEnglishCounterW(self.query, path, 0,
                                       ctypes.byref(self.counter))
        if not _ok(rc):
            self.err = "PdhAddEnglishCounterW rc=%#x" % _u32(rc)
            self.lib.PdhCloseQuery(self.query)
            self.query = ctypes.c_void_p()

    @property
    def alive(self):
        return bool(self.query.value)

    def tick(self):
        """只做一次 Collect（不取数），用于在 tick 之间「顶着」速率计数器。"""
        if self.alive:
            self.lib.PdhCollectQueryData(self.query)

    def read(self):
        """取本路所有实例。返回 [(实例名, 值)]；不可用返回 None。"""
        if not self.alive:
            return None
        size = wt.DWORD(0)
        count = wt.DWORD(0)
        rc = _u32(self.lib.PdhGetFormattedCounterArrayW(
            self.counter, PDH_FMT_DOUBLE,
            ctypes.byref(size), ctypes.byref(count), None))
        if rc not in (0, PDH_MORE_DATA):
            self.err = "取长度失败 rc=%#x" % rc
            return None
        if not size.value:
            return []
        buf = ctypes.create_string_buffer(size.value)
        rc = _u32(self.lib.PdhGetFormattedCounterArrayW(
            self.counter, PDH_FMT_DOUBLE,
            ctypes.byref(size), ctypes.byref(count), buf))
        if rc != 0:
            self.err = "取数组失败 rc=%#x" % rc
            return None
        arr = ctypes.cast(buf, ctypes.POINTER(_PdhFmtItem))
        out = []
        for i in range(count.value):
            try:
                out.append((arr[i].szName or "", arr[i].FmtValue.doubleValue))
            except Exception:                          # noqa: BLE001
                continue
        self.err = ""
        return out


C_ENGINE = r"\GPU Engine(*)\Utilization Percentage"
C_ADAPTER_MEM = r"\GPU Adapter Memory(*)\Dedicated Usage"

# ACPI 热区：Windows 用户态唯一能读到的温度，与 MSAcpi_ThermalZoneTemperature
# 是同一份固件数据，但走 PDH 不用起 PowerShell 进程（毫秒级，可放进 1 Hz 采样）。
# 两个计数器取其一：High Precision 是 0.1 K，精度够用来判断传感器活不活。
C_THERMAL = r"\Thermal Zone Information(*)\Temperature"
C_THERMAL_HI = r"\Thermal Zone Information(*)\High Precision Temperature"


class _Pdh(object):
    def __init__(self):
        self.ok = False
        self.err = ""
        self.counters = {}
        self.primed = False
        if not IS_WIN:
            self.err = "非 Windows"
            return
        try:
            lib = ctypes.WinDLL("pdh")
        except Exception as exc:                       # noqa: BLE001
            self.err = "加载 pdh.dll 失败: %r" % (exc,)
            return
        lib.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_void_p,
                                      ctypes.POINTER(ctypes.c_void_p)]
        lib.PdhOpenQueryW.restype = wt.LONG
        lib.PdhAddEnglishCounterW.argtypes = [ctypes.c_void_p, wt.LPCWSTR,
                                              ctypes.c_size_t,
                                              ctypes.POINTER(ctypes.c_void_p)]
        lib.PdhAddEnglishCounterW.restype = wt.LONG
        lib.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
        lib.PdhCollectQueryData.restype = wt.LONG
        lib.PdhGetFormattedCounterArrayW.argtypes = [
            ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
            ctypes.POINTER(wt.DWORD), ctypes.c_void_p]
        lib.PdhGetFormattedCounterArrayW.restype = wt.LONG
        lib.PdhCloseQuery.argtypes = [ctypes.c_void_p]
        self.lib = lib
        self.ok = True
        for path in (C_ENGINE, C_ADAPTER_MEM, C_THERMAL, C_THERMAL_HI):
            self.counters[path] = _PdhCounter(lib, path)
        self._warmup()

    def _warmup(self):
        """速率型计数器要两个采样点才出值：先打两拍（合计约 0.2 s，只在启动时一次）。"""
        try:
            for c in self.counters.values():
                c.tick()
            time.sleep(0.2)
            for c in self.counters.values():
                c.tick()
            self.primed = True
        except Exception:                              # noqa: BLE001
            self.primed = True

    def rows(self, path):
        c = self.counters.get(path)
        if c is None:
            return None
        c.tick()
        return c.read()

    def status(self):
        return {p: {"alive": c.alive, "err": c.err}
                for p, c in self.counters.items()}


_PDH = None


def _pdh():
    global _PDH
    if _PDH is None:
        _PDH = _Pdh()
    return _PDH


# --------------------------------------------------------------------------
# ACPI 热区：Windows 用户态唯一可读的温度
#
# 先说清楚边界：CPU 的 DTS/Tctl 只能用 rdmsr 读，那是特权指令，用户态执行直接
# #GP。AIDA64 能读是因为它加载了内核驱动（本机实测 AIDA64Driver 处于 Running，
# 文件 kerneld-x64.sys）。所以「照 AIDA64 的方式读」= 必须有签名驱动，绕不开。
#
# 用户态剩下的唯一温度来源就是固件通过 ACPI 暴露的热区。它的可靠性取决于主板
# 厂商有没有认真实现 _TMP：
#   · 笔记本 / 部分迷你主机：热区就是 CPU/主板真温度，随负载变化，可用；
#   · 不少桌面主板：DSDT 里 _TMP 直接返回常量（本机 TZ00 恒 27.85 ℃、TZ10 恒
#     16.85 ℃，86% 负载跑 78 秒变化 0.00 ℃）。把它当 CPU 温度会显示一个"很凉快"
#     的假数，比显示「—」糟得多。
#
# 因此这里做**活体检测**，不猜、不硬编码：
#   跨度 ≥1.0 ℃           -> 判为活传感器，采用，并把热区名写进 temp_src
#   观察满 180 s 仍 ≤0.35 ℃ -> 判为常量，永久排除（不再参与，也不再采样它）
# 结论会体现在 /api/sensors 的 acpi.state（live / constant / probing / unavailable），
# 排障时一眼能看出这台机器的固件到底给不给数据。
# --------------------------------------------------------------------------
_TZ_TAIL_RE = re.compile(r"[\\/]([^\\/]+)$")


def _tz_name(instance):
    """PDH 实例名 → 短名。实际返回形如 `\\_TZ.TZ00`（大写），统一成 tz00。"""
    name = (instance or "").strip().lower()
    if name.startswith("\\_tz."):
        return name[5:]
    m = _TZ_TAIL_RE.search(name)
    return m.group(1) if m else name


def acpi_zones():
    """读 ACPI 热区，返回 {热区名: {"c": 摄氏度, "k": 开尔文}}；读不到返回 {}。

    优先用 0.1 K 的 High Precision 计数器；没有就退回整数 K 的 Temperature。
    值非法（<=0 K）直接丢，避免把读失败当成绝对零度。
    """
    pdh = _pdh()
    if not pdh.ok:
        return {}
    out = {}
    for name, val in pdh.rows(C_THERMAL_HI) or []:
        if val is None or val <= 0:
            continue
        out[_tz_name(name)] = {"c": round(float(val) / 10.0 - 273.15, 2),
                               "k": round(float(val) / 10.0, 2)}
    if out:
        return out
    for name, val in pdh.rows(C_THERMAL) or []:
        if val is None or val <= 0:
            continue
        out[_tz_name(name)] = {"c": round(float(val) - 273.15, 2),
                               "k": round(float(val), 2)}
    return out


class _Thermal(object):
    """ACPI 热区活体检测：只有真正会动的热区才允许当温度源。"""

    WINDOW = 300.0       # 只保留最近 5 分钟的历史，够看出一个热区会不会动
    SPAN_LIVE = 1.0      # 跨度达到 1 ℃ 就是活传感器（0.1 K 计数器的噪声远小于此）
    SPAN_DEAD = 0.35     # 常量判定的上限（留出 0.1 K 量化的余量）
    MIN_OBS = 180.0      # 至少观察 3 分钟再判「常量」，避免开机瞬间误杀
    MIN_SAMPLES = 5

    def __init__(self):
        self.hist = {}
        self.t0 = 0.0
        self.dead = set()
        self.last = {}
        self.live_src = ""

    def observe(self, zones, now=None):
        """喂一次采样。zones 为空也要喂，保证 last 反映"这一拍读不到"。"""
        now = time.time() if now is None else now
        if not self.t0:
            self.t0 = now
        self.last = zones or {}
        for name, d in self.last.items():
            if name in self.dead:
                continue
            h = self.hist.setdefault(name, [])
            h.append((now, d["c"]))
            cut = now - self.WINDOW
            while h and h[0][0] < cut:
                h.pop(0)
        for name, h in self.hist.items():
            if name in self.dead or len(h) < self.MIN_SAMPLES:
                continue
            span = max(x[1] for x in h) - min(x[1] for x in h)
            if span >= self.SPAN_LIVE:
                continue
            if now - h[0][0] >= self.MIN_OBS and span <= self.SPAN_DEAD:
                self.dead.add(name)

    def span(self, name):
        h = self.hist.get(name) or []
        if not h:
            return 0.0
        return round(max(x[1] for x in h) - min(x[1] for x in h), 2)

    def pick(self):
        """返回 (温度, 来源)。没有活体热区时返回 (None, "")。"""
        cand = [(d["c"], name) for name, d in self.last.items()
                if name not in self.dead and self.span(name) >= self.SPAN_LIVE]
        if not cand:
            self.live_src = ""
            return None, ""
        # 多个活体热区时取最热的：机箱内 CPU 区几乎总是最高温的那个
        cand.sort(reverse=True)
        temp, name = cand[0]
        self.live_src = "acpi:" + name
        return temp, self.live_src

    def state(self):
        if self.live_src:
            return "live"
        if not self.hist:
            return "unavailable"
        if self.dead and len(self.dead) >= len(self.hist):
            return "constant"       # 全部热区都被判为固件常量：没有用户态温度源
        return "probing"

    def report(self):
        return {
            "state": self.state(),
            "signal": self.live_src,
            "elapsed_s": round(time.time() - self.t0, 1) if self.t0 else 0.0,
            "zones": {n: {"c": d["c"], "span": self.span(n),
                          "dead": n in self.dead}
                      for n, d in self.last.items()},
        }


_THERM = _Thermal()


def win32_temp_probe():
    """诊断用：Win32_TemperatureProbe / Win32_Fan 到底有没有可读值。

    Windows 会无条件返回这几个类（本机各 2 个、3 个实例），但 CurrentReading /
    DesiredSpeed 全是空 —— 只看实例数会误以为「有传感器」。这里数的是**非空读数**。
    仅在 /api/sensors 被调用时执行（起一次 PowerShell，约 1 s），不进采样循环。
    """
    if not IS_WIN:
        return {}
    ps = ("$t=@(Get-CimInstance Win32_TemperatureProbe -EA SilentlyContinue);"
          "$f=@(Get-CimInstance Win32_Fan -EA SilentlyContinue);"
          "'{0};{1};{2};{3}' -f $t.Count,"
          "($t|Where-Object{$null -ne $_.CurrentReading}).Count,"
          "$f.Count,($f|Where-Object{$null -ne $_.DesiredSpeed}).Count")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive",
                            "-Command", ps], capture_output=True, timeout=25,
                           creationflags=0x08000000)
        parts = r.stdout.decode("mbcs", "replace").strip().split(";")
        if len(parts) == 4:
            return {"temp_probe": int(parts[0]), "temp_readable": int(parts[1]),
                    "fan": int(parts[2]), "fan_readable": int(parts[3])}
    except Exception as exc:                           # noqa: BLE001
        return {"error": repr(exc)[:120]}
    return {}


# --------------------------------------------------------------------------
# GPU 占用率：\\GPU Engine(*) 每个进程 × 每种引擎各给一条实例（本机实测 281 条）
#
# 算法（与任务管理器同口径）：
#   1. 按 luid 把它们分开——有核显 + 独显的机器上两块的实例是混在一起的；
#   2. 在同一块卡内，按引擎类型（3D / Copy / VideoDecode / Compute…）把各进程的
#      占用率求和 = 该引擎的整卡利用率；
#   3. 对外给「最忙的那个引擎」的值。任务管理器的 GPU 利用率就是这个定义，
#      既不会像求和那样超过 100%，也不会像取最大值那样漏掉视频解码。
# --------------------------------------------------------------------------
_LUID_RE = re.compile(r"luid_(0x[0-9a-fA-F]+)_(0x[0-9a-fA-F]+)")
_ENG_RE = re.compile(r"engtype_(.+)$")
_TAIL_NUM_RE = re.compile(r"_\d+$")


def _split_instance(name):
    """实例名 → (luid 键, 引擎名)。解析不出来返回 (None, None)。"""
    low = (name or "").lower()
    m = _LUID_RE.search(low)
    luid = (m.group(1) + "_" + m.group(2)) if m else ""
    e = _ENG_RE.search(low)
    eng = e.group(1).strip() if e else ""
    # Compute_0 / Compute_1 是同一引擎的两个实例，去掉尾部序号才能正确求和
    eng = _TAIL_NUM_RE.sub("", eng)
    return luid, eng


_PRIMARY = {"luid": "", "ts": 0.0}


def _primary_luid(mem_rows):
    """选主显卡：专用显存占用最多的那块（核显通常远小于独显）。"""
    now = time.time()
    cand = {}
    for name, val in mem_rows or []:
        luid, _ = _split_instance(name)
        if not luid:
            continue
        cand[luid] = max(cand.get(luid, 0.0), val or 0.0)
    if cand:
        best = max(cand, key=lambda k: cand[k])
        _PRIMARY.update(luid=best, ts=now)
        return best
    # 这一拍没读到，沿用 5 分钟内的结果
    if _PRIMARY["luid"] and now - _PRIMARY["ts"] < 300:
        return _PRIMARY["luid"]
    return ""


def gpu_engine_usage():
    """返回 {usage, by_engine, instances, err}；取不到时 usage=None。"""
    pdh = _pdh()
    if not pdh.ok:
        return {"usage": None, "by_engine": {}, "instances": 0, "err": pdh.err}
    mem_rows = pdh.rows(C_ADAPTER_MEM)
    primary = _primary_luid(mem_rows)
    rows = pdh.rows(C_ENGINE)
    if rows is None:
        return {"usage": None, "by_engine": {}, "instances": 0,
                "err": pdh.counters[C_ENGINE].err or "读取失败"}
    if not rows:
        # 计数器在但没有实例：GPU 完全空闲（或刚启动还没填充）
        return {"usage": 0.0, "by_engine": {}, "instances": 0, "err": ""}
    by = {}
    for name, val in rows:
        luid, eng = _split_instance(name)
        if primary and luid and luid != primary:
            continue                       # 只算主显卡，避免核显+独显叠加
        key = eng or "other"
        by[key] = by.get(key, 0.0) + (val or 0.0)
    by = {k: min(100.0, round(v, 1)) for k, v in by.items() if v > 0.0}
    usage = min(100.0, round(max(by.values()), 1)) if by else 0.0
    return {"usage": usage, "by_engine": by, "instances": len(rows), "err": ""}


def gpu_mem_used_mb():
    """主显卡专用显存已用（MB）。Dedicated Usage 是「大整数原始计数」，单位字节。"""
    pdh = _pdh()
    if not pdh.ok:
        return None
    rows = pdh.rows(C_ADAPTER_MEM)
    if not rows:
        return None
    primary = _primary_luid(rows)
    best = None
    for name, val in rows:
        luid, _ = _split_instance(name)
        if primary and luid and luid != primary:
            continue
        best = max(best or 0.0, val or 0.0)
    if best is None:
        return None
    mb = round(best / 1048576.0)
    return mb if 0 <= mb <= 1024 * 1024 else None


# --------------------------------------------------------------------------
# 通道 2a：NVIDIA NVML（nvml.dll 随驱动装在 System32，用户态直读、免提权）
# --------------------------------------------------------------------------
NVML_TEMPERATURE_GPU = 0
NVML_CLOCK_GRAPHICS = 0

_NVML = {"tried": False, "lib": None, "dev": None, "err": ""}


class _NvmlMemory(ctypes.Structure):
    _fields_ = [("total", ctypes.c_ulonglong),
                ("free", ctypes.c_ulonglong),
                ("used", ctypes.c_ulonglong)]


class _NvmlUtil(ctypes.Structure):
    _fields_ = [("gpu", ctypes.c_uint), ("memory", ctypes.c_uint)]


def _nvml_init():
    if _NVML["tried"]:
        return _NVML["lib"]
    _NVML["tried"] = True
    if not IS_WIN:
        return None
    try:
        lib = ctypes.WinDLL("nvml.dll")
    except Exception:                                  # noqa: BLE001
        _NVML["err"] = "无 nvml.dll（非 NVIDIA 平台）"
        return None
    try:
        lib.nvmlInit_v2.restype = ctypes.c_int
        if lib.nvmlInit_v2() != 0:
            _NVML["err"] = "nvmlInit 失败"
            return None
        cnt = ctypes.c_uint(0)
        lib.nvmlDeviceGetCount_v2.argtypes = [ctypes.POINTER(ctypes.c_uint)]
        if not _ok(lib.nvmlDeviceGetCount_v2(ctypes.byref(cnt))) or not cnt.value:
            _NVML["err"] = "没有 NVIDIA 设备"
            return None
        # 多卡机器上按显存挑最大的那块，而不是盲取 index 0
        best, best_mem = None, -1
        for i in range(min(cnt.value, 8)):
            h = ctypes.c_void_p()
            lib.nvmlDeviceGetHandleByIndex_v2.argtypes = [ctypes.c_uint,
                                                          ctypes.POINTER(ctypes.c_void_p)]
            if not _ok(lib.nvmlDeviceGetHandleByIndex_v2(i, ctypes.byref(h))):
                continue
            m = _NvmlMemory()
            lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p,
                                                    ctypes.POINTER(_NvmlMemory)]
            if _ok(lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m))) and m.total > best_mem:
                best, best_mem = h, m.total
        if best is None:
            _NVML["err"] = "取设备句柄失败"
            return None
        _NVML.update(lib=lib, dev=best, err="")
        return lib
    except Exception as exc:                           # noqa: BLE001
        _NVML["err"] = repr(exc)[:120]
        return None


def _nvml_gpu():
    lib = _nvml_init()
    if not lib or not _NVML["dev"]:
        return None
    h = _NVML["dev"]
    out = {"vendor": "nvidia", "src": "nvml"}
    try:
        v = ctypes.c_uint(0)
        lib.nvmlDeviceGetTemperature.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                 ctypes.POINTER(ctypes.c_uint)]
        if _ok(lib.nvmlDeviceGetTemperature(h, NVML_TEMPERATURE_GPU, ctypes.byref(v))):
            t = float(v.value)
            if 0 <= t <= 130:
                out["temp_c"] = t
        u = _NvmlUtil()
        lib.nvmlDeviceGetUtilizationRates.argtypes = [ctypes.c_void_p,
                                                      ctypes.POINTER(_NvmlUtil)]
        if _ok(lib.nvmlDeviceGetUtilizationRates(h, ctypes.byref(u))):
            out["usage"] = float(u.gpu)
        pw = ctypes.c_uint(0)
        lib.nvmlDeviceGetPowerUsage.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(ctypes.c_uint)]
        if _ok(lib.nvmlDeviceGetPowerUsage(h, ctypes.byref(pw))):
            w = pw.value / 1000.0                     # mW → W
            if 0.0 <= w <= 1500.0:
                out["power_w"] = round(w, 1)
        f = ctypes.c_uint(0)
        lib.nvmlDeviceGetFanSpeed.argtypes = [ctypes.c_void_p,
                                              ctypes.POINTER(ctypes.c_uint)]
        if _ok(lib.nvmlDeviceGetFanSpeed(h, ctypes.byref(f))):
            out["fan_pct"] = float(f.value)           # 百分比，不是 rpm
        ck = ctypes.c_uint(0)
        lib.nvmlDeviceGetClockInfo.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                               ctypes.POINTER(ctypes.c_uint)]
        if _ok(lib.nvmlDeviceGetClockInfo(h, NVML_CLOCK_GRAPHICS, ctypes.byref(ck))):
            out["freq"] = int(ck.value)
        m = _NvmlMemory()
        lib.nvmlDeviceGetMemoryInfo.argtypes = [ctypes.c_void_p,
                                                ctypes.POINTER(_NvmlMemory)]
        if _ok(lib.nvmlDeviceGetMemoryInfo(h, ctypes.byref(m))):
            out["vram_used_mb"] = int(m.used // 1048576)
            out["vram_total_mb"] = int(m.total // 1048576)
    except Exception:                                  # noqa: BLE001
        return None
    return out


# --------------------------------------------------------------------------
# 通道 2b：AMD ADL（atiadlxx.dll 随驱动装，ADL2 接口）
#
# 代际差异（本机实测，必须在代码里承认）：
#   * ADL2_Overdrive6_Temperature_Get 在 RDNA3（7900 XT）返回 -8（不支持），
#     所以它只能当「老卡兜底」，不能当主路径；
#   * 新版 PMLog 表（ADL2_New_QueryPMLogData_Get）在 RDNA3 上 rc=0，能出数。
#
# PMLog 是 256 个 (supported, value) 槽位，槽位含义由 ADL SDK 的 adl_defines.h
# 固定（PMLOG_CLK_GFXCLK=1, PMLOG_CLK_MEMCLK=2, PMLOG_TEMPERATURE_EDGE=8,
# PMLOG_TEMPERATURE_MEM=9, PMLOG_TEMPERATURE_HOTSPOT=27）。
# 4.25：以前只取槽位 8 温度，实测 7900 XT 的槽位 1 就是核心频率（1366 MHz），
# 却被丢弃导致 freq 一直为空。现在补上核心频率/显存频率/热点温度，全部带
# 合理性闸门（越界或 0 一律不要），宁可少显示也不报错数。功率槽（ASIC=23 /
# GFX=30）本机驱动没返回，仍留给侧车，不在这里硬凑。
# --------------------------------------------------------------------------
PMLOG_CLK_GFXCLK = 1
PMLOG_CLK_MEMCLK = 2
PMLOG_TEMP_EDGE = 8
PMLOG_TEMP_MEM = 9
PMLOG_TEMP_HOTSPOT = 27
PMLOG_SLOTS = 256

_ADL = {"tried": False, "lib": None, "ctx": None, "adapter": -1, "err": ""}


def _adl_init():
    if _ADL["tried"]:
        return _ADL["ctx"]
    _ADL["tried"] = True
    if not IS_WIN:
        return None
    sysdir = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
    dll = os.path.join(sysdir, "atiadlxx.dll")
    if not os.path.exists(dll):
        _ADL["err"] = "无 atiadlxx.dll（非 AMD 平台）"
        return None
    try:
        lib = ctypes.WinDLL(dll)
        # ADL 要求调用方提供 malloc 回调（它自己分配内部结构）
        MALLOC = ctypes.CFUNCTYPE(ctypes.c_void_p, ctypes.c_int)
        libc = ctypes.CDLL("msvcrt")
        holder = {"cb": MALLOC(lambda n: libc.malloc(n))}
        lib.ADL2_Main_Control_Create.argtypes = [MALLOC, ctypes.c_int,
                                                 ctypes.POINTER(ctypes.c_void_p)]
        lib.ADL2_Main_Control_Create.restype = ctypes.c_int
        ctx = ctypes.c_void_p()
        if lib.ADL2_Main_Control_Create(holder["cb"], 1, ctypes.byref(ctx)) != 0 \
                or not ctx.value:
            _ADL["err"] = "Main_Control_Create 失败"
            return None
        lib.ADL2_Adapter_Primary_Get.argtypes = [ctypes.c_void_p,
                                                 ctypes.POINTER(ctypes.c_int)]
        lib.ADL2_Adapter_Primary_Get.restype = ctypes.c_int
        ai = ctypes.c_int(0)
        if lib.ADL2_Adapter_Primary_Get(ctx, ctypes.byref(ai)) != 0:
            _ADL["err"] = "取主适配器失败"
            return None
        lib.ADL2_New_QueryPMLogData_Get.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                    ctypes.c_void_p]
        lib.ADL2_New_QueryPMLogData_Get.restype = ctypes.c_int
        lib.ADL2_Overdrive6_Temperature_Get.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                        ctypes.POINTER(ctypes.c_int)]
        lib.ADL2_Overdrive6_Temperature_Get.restype = ctypes.c_int
        _ADL.update(lib=lib, ctx=ctx, adapter=ai.value, err="")
        _ADL["keep"] = holder          # 回调必须一直被引用，否则会被 GC 掉
        return ctx
    except Exception as exc:                           # noqa: BLE001
        _ADL["err"] = repr(exc)[:120]
        return None


def _adl_pmlog_raw():
    """返回 {槽位: 值}（只含 supported 且非 0/-1 的槽位）；失败返回 None。"""
    ctx = _adl_init()
    if not ctx:
        return None
    try:
        buf = (ctypes.c_int * (1 + PMLOG_SLOTS * 2))()
        buf[0] = ctypes.sizeof(buf)
        rc = _ADL["lib"].ADL2_New_QueryPMLogData_Get(ctx, _ADL["adapter"],
                                                     ctypes.byref(buf))
        if rc != 0:
            _ADL["err"] = "PMLog rc=%d" % rc
            return None
        out = {}
        for sid in range(PMLOG_SLOTS):
            if buf[1 + sid * 2]:
                val = buf[2 + sid * 2]
                if val not in (0, -1):
                    out[sid] = val
        return out
    except Exception:                                  # noqa: BLE001
        return None


def _adl_gpu():
    ctx = _adl_init()
    if not ctx:
        return None
    out = {"vendor": "amd", "src": "adl"}
    raw = _adl_pmlog_raw()
    if raw:
        edge = raw.get(PMLOG_TEMP_EDGE)
        if edge is not None and 20 <= edge <= 115:      # 合理性闸门：越界一律丢弃
            out["temp_c"] = float(edge)
            out["temp_src"] = "adl_pmlog"
        # 4.25：核心频率（槽位1）。GPU 时钟合理范围 100~3000 MHz（超频卡放宽到 3500）
        gfx = raw.get(PMLOG_CLK_GFXCLK)
        if gfx is not None and 100 <= gfx <= 3500:
            out["freq"] = int(gfx)
        # 显存频率（槽位2）。GDDR6 空闲会深度降频（7900XT 实测 82 MHz），负载时
        # 升到 1250 MHz 左右；下限放到 50 才能覆盖空闲真值，仍远低于噪声区间。
        memclk = raw.get(PMLOG_CLK_MEMCLK)
        if memclk is not None and 50 <= memclk <= 2500:
            out["mem_freq"] = int(memclk)
        # 热点温度（槽位27），仅作附加信息，不替代边缘温度
        hot = raw.get(PMLOG_TEMP_HOTSPOT)
        if hot is not None and 20 <= hot <= 125:
            out["hotspot_c"] = float(hot)
    if not out.get("temp_c"):
        # 老卡兜底：Overdrive6 返回的是 1/1000 ℃
        try:
            t = ctypes.c_int(0)
            if _ADL["lib"].ADL2_Overdrive6_Temperature_Get(
                    ctx, _ADL["adapter"], ctypes.byref(t)) == 0:
                c = t.value / 1000.0
                if 20 <= c <= 115:
                    out["temp_c"] = round(c, 1)
                    out["temp_src"] = "adl_od6"
        except Exception:                              # noqa: BLE001
            pass
    # 4.25：以前温度读不到就整体返回 None，会把已读到的频率也丢掉。
    # 现在温度/频率只要有一样就返回，调用方各取各的字段（temp_c / freq）。
    if not out.get("temp_c") and not out.get("freq"):
        return None
    return out


def vendor_gpu():
    return _nvml_gpu() or _adl_gpu()


# --------------------------------------------------------------------------
# 通道 3：被动复用已运行的传感器程序（用户零配置；没装就等于没有）
#
#   3a. LibreHardwareMonitor 的 Remote Web Server（默认 http://127.0.0.1:8085/data.json）
#   3b. AIDA64 的共享内存（设置 → 外部应用程序 → 启用共享内存）
#
# 两者的输出结构完全不同，但都可以归约成「(传感器路径, 值字符串)」列表，
# 因此共用同一个解析器：按单位（°C / RPM / W）和路径关键字分流到 CPU/GPU/风扇。
# --------------------------------------------------------------------------
BRIDGE_WEB = (os.environ.get("ELEC_SENSOR_WEB") or "").rstrip("/") or "http://127.0.0.1:8085"
_BRIDGE = {"fail_until": 0.0, "provider": ""}

LHM_EXE = "librehardwaremonitor.exe"
LHM_CFG = "LibreHardwareMonitor.config"
_LHM = {"ts": 0.0, "info": None}
_LHM_TTL = 30.0


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD), ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD), ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]


def _proc_paths(exe_name):
    """枚举指定 exe 名的进程完整路径（Toolhelp32 + QueryFullProcessImageName）。

    免提权：QueryFullProcessImageName 走 PROCESS_QUERY_LIMITED_INFORMATION，
    对同会话的更高完整性进程通常也能取到；取不到就跳过，绝不抛异常。
    """
    out = []
    if not IS_WIN:
        return out
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
    k32.OpenProcess.restype = wt.HANDLE
    k32.QueryFullProcessImageNameW.argtypes = [wt.HANDLE, wt.DWORD, wt.LPWSTR,
                                               ctypes.POINTER(wt.DWORD)]
    k32.Process32FirstW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    k32.Process32NextW.argtypes = [wt.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)      # TH32CS_SNAPPROCESS
    if not snap or snap == wt.HANDLE(-1).value:
        return out
    try:
        pe = _PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(pe)
        ok_ = k32.Process32FirstW(snap, ctypes.byref(pe))
        while ok_:
            if pe.szExeFile.lower() == exe_name:
                h = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
                if h:
                    try:
                        buf = ctypes.create_unicode_buffer(1024)
                        n = wt.DWORD(1024)
                        if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
                            if buf.value:
                                out.append(buf.value)
                    finally:
                        k32.CloseHandle(h)
            ok_ = k32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        k32.CloseHandle(snap)
    return out


def _lhm_home():
    """LHM 安装目录：运行中的进程优先，其次常见安装位置。找不到返回空串。"""
    for p in _proc_paths(LHM_EXE):
        d = os.path.dirname(p)
        if os.path.isfile(os.path.join(d, LHM_CFG)) or os.path.isfile(p):
            return d
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        d = os.path.join(base, "LibreHardwareMonitor")
        if os.path.isfile(os.path.join(d, "LibreHardwareMonitor.exe")):
            return d
    return ""


def _lhm_cfg():
    """读 LHM 的 .config（.NET appSettings XML）→ dict；读不到返回 {}。"""
    home = _lhm_home()
    if not home:
        return {}
    try:
        import xml.etree.ElementTree as ET
        root = ET.parse(os.path.join(home, LHM_CFG)).getroot()
    except Exception:                                  # noqa: BLE001
        return {}
    out = {}
    for node in root.iter("add"):
        k, v = node.get("key"), node.get("value")
        if k:
            out[k] = v if v is not None else ""
    return out


def lhm_info(force=False):
    """这台机器上的 LHM 状态（给「装了但没开 Web 服务」用）。

    返回 {installed, running, home, port, web, auth}：
      installed  找到 exe / 配置目录
      running    进程在跑
      port       配置里的 listenerPort（用户可能改过，默认 8085）
      web        配置里 runWebServer 是否为 true（**都是"出生"时的默认值：
                 全新安装没有这个键，等于关闭**）
      auth       authenticationEnabled 是否为 true（开了插件读不到）
    注意 web/auth 只是「上次退出时落盘的快照」，运行中在菜单里改过不会立刻
    反映出来——所以真正能不能读，仍以桥探测的返回值为准，这里只用于解释原因。
    """
    now = time.time()
    if not force and _LHM["info"] is not None and (now - _LHM["ts"]) < _LHM_TTL:
        return dict(_LHM["info"])
    paths = _proc_paths(LHM_EXE)
    home = _lhm_home()
    cfg = _lhm_cfg() if home else {}
    port = 8085
    try:
        if cfg.get("listenerPort"):
            port = int(cfg["listenerPort"])
    except (TypeError, ValueError):
        port = 8085
    info = {
        "installed": bool(home),
        "running": bool(paths),
        "home": home,
        "port": port,
        "web": str(cfg.get("runWebServer", "")).lower() == "true",
        "auth": str(cfg.get("authenticationEnabled", "")).lower() == "true",
    }
    _LHM.update(ts=now, info=info)
    return dict(info)


def _walk_lhm(node, path, out):
    text = (node.get("Text") or "").strip()
    val = (node.get("Value") or "").strip()
    here = path + [text] if text else path
    if val:
        out.append(("/".join(here), val))
    for ch in (node.get("Children") or []):
        _walk_lhm(ch, here, out)


def _lhm_urls():
    """候选地址：环境变量 > 默认 8085 > 配置里实际写的 listenerPort。

    LHM 的端口用户可以在菜单里改，写死在 8085 就会漏读，所以这里跟着
    它的配置文件走（读不到配置就只剩默认值，与旧版行为一致）。
    """
    if os.environ.get("ELEC_SENSOR_WEB"):
        env = os.environ["ELEC_SENSOR_WEB"].rstrip("/")
        if env:
            return [env]
    urls = [BRIDGE_WEB]
    port = lhm_info().get("port")
    if port and port != 8085:
        cand = "http://127.0.0.1:%d" % port
        if cand not in urls:
            urls.append(cand)
    return urls


def _read_lhm():
    """LHM 的 data.json → [(路径, 值)]；失败返回 None。"""
    for base in _lhm_urls():
        try:
            req = urllib.request.Request(base + "/data.json",
                                         headers={"Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                tree = json.loads(resp.read().decode("utf-8", "replace"))
        except Exception:                              # noqa: BLE001
            continue
        if not isinstance(tree, dict):
            continue
        out = []
        _walk_lhm(tree, [], out)
        if out:
            return out
    return None


# AIDA64 共享内存布局：DWORD version; DWORD count; {char id[5]; char label[65];
# char value[13]} Sensor[25];  每条 83 字节，结构体按 1 字节对齐
AIDA_SM_NAME = "AIDA64_SensorValues"
AIDA_SLOTS = 25
AIDA_ENTRY = 83
AIDA_HEAD = 8
# id 前缀 → 量纲。AIDA64 的 value 字段是纯数字，单位信息编码在 id 里。
# 只认我们要的三类；其它前缀（电压、电流、时钟）一律不解析，避免量纲搞错。
AIDA_UNIT_BY_PREFIX = {"T": " °C", "F": " RPM", "P": " W"}

_k32 = ctypes.WinDLL("kernel32", use_last_error=True) if IS_WIN else None


def _read_aida():
    """AIDA64 共享内存 → [(标签, 值)]；未开启或未运行返回 None。

    注意：value 字段只有 13 字节且必须是 ASCII，所以**没有单位**（写不进 °），
    真实内容形如 "62.50"、"1820"、"48.30"。单位只能由 id 前缀推：
        T* 温度(℃)   F* 风扇(RPM)   P* 功率(W)
    这三类正是我们要的；其余前缀（电压 C*/M* 等）直接丢弃——宁可少读，
    也不凭猜给一个错量纲的数字。
    """
    if not IS_WIN:
        return None
    try:
        _k32.OpenFileMappingW.restype = wt.HANDLE
        _k32.OpenFileMappingW.argtypes = [wt.DWORD, wt.BOOL, wt.LPCWSTR]
        _k32.MapViewOfFile.restype = ctypes.c_void_p
        _k32.MapViewOfFile.argtypes = [wt.HANDLE, wt.DWORD, wt.DWORD, wt.DWORD,
                                       ctypes.c_size_t]
        _k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
        h = _k32.OpenFileMappingW(0x0004, False, AIDA_SM_NAME)   # FILE_MAP_READ
        if not h:
            return None
        p = _k32.MapViewOfFile(h, 0x0004, 0, 0, 0)
        if not p:
            _k32.CloseHandle(h)
            return None
        try:
            total = AIDA_HEAD + AIDA_ENTRY * AIDA_SLOTS
            raw = ctypes.string_at(p, total)
        finally:
            _k32.UnmapViewOfFile(ctypes.c_void_p(p))
            _k32.CloseHandle(h)
        count = int.from_bytes(raw[4:8], "little")
        count = max(0, min(count, AIDA_SLOTS))
        out = []
        for i in range(count):
            off = AIDA_HEAD + AIDA_ENTRY * i
            chunk = raw[off:off + AIDA_ENTRY]
            sid = chunk[0:5].split(b"\x00")[0].decode("ascii", "replace").strip()
            label = chunk[5:70].split(b"\x00")[0].decode("mbcs", "replace").strip()
            value = chunk[70:83].split(b"\x00")[0].decode("ascii", "replace").strip()
            if not label or not value:
                continue
            unit = AIDA_UNIT_BY_PREFIX.get(sid[:1].upper(), "") if sid else ""
            if not unit and not _unit(value):
                continue                    # 不知道量纲的条目一律不要
            out.append((label, value if _unit(value) else (value + unit)))
        return out or None
    except Exception:                                  # noqa: BLE001
        return None


def _parse_entries(entries):
    """把 (路径, 值) 列表归约成 CPU/GPU/风扇字段。

    映射故意写成「关键词 + 单位」而不是硬编码名字：不同主板/CPU 的传感器
    命名差异极大（Tctl / Tdie / Package / Core Max / CPU Package …），
    写死单一名字必然踩空。
    """
    out = {"leaves": len(entries or [])}
    cpu_t, cpu_p, fans, gpu_t, gpu_p, gpu_f = [], [], [], [], [], []
    for path, val in (entries or []):
        low = path.lower()
        num = _num(val)
        if num is None:
            continue
        unit = _unit(val)
        is_gpu = any(k in low for k in ("radeon", "nvidia", "geforce", "graphics",
                                        "gpu", "arc a", "intel(r) arc"))
        if unit == "c":
            if is_gpu:
                gpu_t.append((path, num))
            elif any(k in low for k in ("core", "package", "tctl", "tdie", "ccd",
                                        "cpu", "socket")):
                cpu_t.append((path, num))
        elif unit == "rpm":
            fans.append((path, num))
        elif unit == "w":
            if is_gpu:
                gpu_p.append((path, num))
            elif any(k in low for k in ("package", "cpu", "socket")):
                cpu_p.append((path, num))
        elif unit in ("mhz", "ghz"):
            # 只取 GPU 的时钟；CPU 侧的 Core #1/Bus Speed 也在 MHz 量级，
            # 混进来会把 5 GHz 的 CPU 频率当成显卡频率报出去。
            if is_gpu:
                gpu_f.append((path, num * 1000.0 if unit == "ghz" else num))
    if cpu_t:
        pref = [x for x in cpu_t if any(k in x[0].lower()
                                        for k in ("tctl", "tdie", "package", "socket"))]
        pick = max(pref or cpu_t, key=lambda x: x[1])
        if 0 <= pick[1] <= 130:
            out["cpu_temp_c"] = round(pick[1], 1)
            out["cpu_temp_src"] = pick[0]
    if cpu_p:
        pick = max(cpu_p, key=lambda x: x[1])
        if 0 <= pick[1] <= 1500:
            out["cpu_power_w"] = round(pick[1], 1)
            out["cpu_power_src"] = pick[0]
    if gpu_t:
        # 热点（Hot Spot）单独报；核心温度优先取名字里带 core 的那个——
        # RDNA3 上 LHM 同时给 GPU Core / GPU Memory / GPU Hot Spot，
        # 直接取最大值会拿到显存温度（实测 68℃ vs 核心 48℃），差 20℃ 会误导。
        hot = [x for x in gpu_t if "hot" in x[0].lower()]
        core = [x for x in gpu_t if "core" in x[0].lower() and x not in hot]
        rest = [x for x in gpu_t if x not in hot and x not in core
                and not any(k in x[0].lower() for k in ("mem", "vram"))]
        for cand in (core, rest, gpu_t):
            if not cand:
                continue
            pick = max(cand, key=lambda x: x[1])
            if 0 <= pick[1] <= 130:
                out["gpu_temp_c"] = round(pick[1], 1)
                out["gpu_temp_src"] = pick[0]
                break
        if hot:
            out["gpu_hotspot_c"] = round(max(x[1] for x in hot), 1)
    if gpu_p:
        pick = max(gpu_p, key=lambda x: x[1])
        if 0 <= pick[1] <= 1500:
            out["gpu_power_w"] = round(pick[1], 1)
            out["gpu_power_src"] = pick[0]
    if gpu_f:
        # 「GPU Core」优先；显存/SoC 时钟不是用户想看的那个数。
        core = [x for x in gpu_f if "core" in x[0].lower()]
        rest = [x for x in gpu_f if not any(k in x[0].lower()
                                            for k in ("mem", "vram", "soc", "link"))]
        cand = core or rest or gpu_f
        good = [x for x in cand if 0 < x[1] <= 5000]
        if good:
            pick = max(good, key=lambda x: x[1])
            out["gpu_freq_mhz"] = int(round(pick[1]))
            out["gpu_freq_src"] = pick[0]
    if fans:
        good = [(p, v) for p, v in fans if 100 <= v <= 8000]
        if good:
            pick = max(good, key=lambda x: x[1])
            out["fan_rpm"] = int(pick[1])
            out["fan_src"] = pick[0]
        out["fan_all"] = [{"path": p, "rpm": int(v)} for p, v in good]
    return out


def bridge_read():
    """读被动侧车。返回 (dict|None, provider)。连续失败后退避 20 秒，避免拖慢采样。"""
    now = time.time()
    if now < _BRIDGE["fail_until"]:
        return None, ""
    entries, provider = _read_lhm(), "lhm"
    if not entries:
        entries, provider = _read_aida(), "aida64"
    if not entries:
        _BRIDGE["fail_until"] = now + 20.0
        _BRIDGE["provider"] = ""
        return None, ""
    _BRIDGE["provider"] = provider
    return _parse_entries(entries), provider


def bridge_provider():
    return _BRIDGE["provider"]


# --------------------------------------------------------------------------
# 汇总
# --------------------------------------------------------------------------
_BUNDLE = {"ts": 0.0, "v": None}
_TTL = 0.9


def read_bundle(force=False):
    """一次取齐所有字段（1 Hz 采样线程调用，内部做 ~0.9 s 缓存）。

    每个字段独立降级：侧车缺失时 CPU 温度是 None，但 GPU 占用照旧由 PDH 给出。
    """
    now = time.time()
    if not force and _BUNDLE["v"] is not None and now - _BUNDLE["ts"] < _TTL:
        return _BUNDLE["v"]

    b, provider = bridge_read()
    b = b or {}
    gu = gpu_engine_usage()
    vg = vendor_gpu() or {}
    mem_mb = gpu_mem_used_mb()

    # CPU 温度的三级来源：侧车（真·Tctl） > ACPI 活体热区（固件温度）> 无。
    # 侧车优先，因为它是从驱动/MSR 拿到的真封装温度；ACPI 只能算间接来源。
    zones = acpi_zones()
    _THERM.observe(zones)
    cpu_temp = b.get("cpu_temp_c")
    cpu_temp_src = b.get("cpu_temp_src", "")
    if cpu_temp is None:
        cpu_temp, cpu_temp_src = _THERM.pick()

    # GPU 温度：本机厂商 DLL 直读优先（最快最准），其次侧车
    gpu_temp = vg.get("temp_c")
    gpu_temp_src = vg.get("temp_src", "vendor") if gpu_temp is not None else ""
    if gpu_temp is None and b.get("gpu_temp_c") is not None:
        gpu_temp = b["gpu_temp_c"]
        gpu_temp_src = "bridge:" + (b.get("gpu_temp_src") or "")
    gpu_power = vg.get("power_w")
    if gpu_power is None:
        gpu_power = b.get("gpu_power_w")
    # 核心频率：NVML 直读优先（NVIDIA），其次侧车的 Clocks/GPU Core（AMD 只能这么拿）
    gpu_freq = vg.get("freq")
    if gpu_freq is None:
        gpu_freq = b.get("gpu_freq_mhz")
    # 占用率：PDH 全平台可用；NVML 的读数更贴近驱动口径，NVIDIA 上用 NVML
    usage = gu.get("usage")
    usage_src = "pdh" if usage is not None else ""
    if vg.get("usage") is not None:
        usage, usage_src = vg["usage"], "nvml"
    if mem_mb is None and vg.get("vram_used_mb") is not None:
        mem_mb = vg["vram_used_mb"]

    bundle = {
        "ts": now,
        "bridge_online": bool(provider),
        "bridge_provider": provider,
        "cpu": {
            "temp_c": cpu_temp,
            "temp_src": cpu_temp_src,
            "power_w": b.get("cpu_power_w"),
            "power_src": b.get("cpu_power_src", ""),
        },
        "gpu": {
            "usage": usage,
            "usage_src": usage_src,
            "usage_by_engine": gu.get("by_engine") or {},
            "engines": gu.get("instances") or 0,
            "temp_c": gpu_temp,
            "temp_src": gpu_temp_src,
            "power_w": gpu_power,
            "freq": gpu_freq,
            "fan_pct": vg.get("fan_pct"),
            "vram_used_mb": mem_mb,
            "vram_total_mb": vg.get("vram_total_mb"),
            "vendor": vg.get("vendor", ""),
        },
        "fan": {
            "rpm": b.get("fan_rpm"),
            "src": b.get("fan_src", ""),
            "all": b.get("fan_all") or [],
        },
        "diag": {
            "pdh_ok": _pdh().ok,
            "pdh_err": _pdh().err,
            "nvml": _NVML["err"] or ("ok" if _NVML["dev"] else ""),
            "adl": _ADL["err"] or ("ok" if _ADL["ctx"] else ""),
            "acpi_state": _THERM.state(),
        },
        # LHM 的「装没装 / 在跑没跑 / Web 服务开没开」——只有装了才有意义。
        # bridge_online=False 时，它就是"为什么没读到"的解释来源。
        "lhm": lhm_info(),
    }
    _BUNDLE.update(ts=now, v=bundle)
    return bundle


def diag():
    """诊断用：各通道明细（供 /api/sensors 与启动日志）。"""
    b = read_bundle(force=True)
    out = dict(b)
    out["pdh_counters"] = _pdh().status() if _pdh().ok else {}
    raw = _adl_pmlog_raw() if _ADL["ctx"] else None
    out["pmlog"] = raw or {}
    out["acpi"] = _THERM.report()
    out["win32"] = win32_temp_probe()
    return out


# --------------------------------------------------------------------------
# 自测 / 命令行
# --------------------------------------------------------------------------
FIXTURE_LHM = {
    "Text": "Sensor", "Children": [
        {"Text": "AMD Ryzen 9 7940HS", "Children": [
            {"Text": "Temperatures", "Children": [
                {"Text": "Core (Tctl/Tdie)", "Value": "62.5 °C"},
                {"Text": "Core Average", "Value": "58.0 °C"}]},
            {"Text": "Powers", "Children": [{"Text": "Package", "Value": "48.0 W"}]},
            {"Text": "Clocks", "Children": [
                {"Text": "Cores (Average)", "Value": "4126.8 MHz"}]},
            {"Text": "Fans", "Children": [
                {"Text": "Fan #1", "Value": "1820 RPM"},
                {"Text": "Fan #2", "Value": "1790 RPM"}]}]},
        {"Text": "AMD Radeon RX 7900 XT", "Children": [
            {"Text": "Temperatures", "Children": [
                {"Text": "GPU Core", "Value": "47.0 °C"},
                {"Text": "GPU Hot Spot", "Value": "58.0 °C"}]},
            {"Text": "Powers", "Children": [{"Text": "GPU Package", "Value": "31.5 W"}]},
            {"Text": "Clocks", "Children": [
                {"Text": "GPU Core", "Value": "2413.0 MHz"},
                {"Text": "GPU Memory", "Value": "1249.0 MHz"}]}]},
    ]}


def _selftest():
    ok_all = True
    cases = []

    def chk(name, cond):
        cases.append((name, bool(cond)))
        return bool(cond)

    # ---- 解析器：LHM 树 ----
    flat = []
    _walk_lhm(FIXTURE_LHM, [], flat)
    p = _parse_entries(flat)
    chk("LHM 解析出叶子节点", len(flat) >= 7)
    chk("CPU 温度取 Tctl/Tdie", p.get("cpu_temp_c") == 62.5)
    chk("CPU 功耗 = 48W", p.get("cpu_power_w") == 48.0)
    chk("GPU 温度取 Core 而非 HotSpot", p.get("gpu_temp_c") == 47.0)
    chk("GPU 热点单独给", p.get("gpu_hotspot_c") == 58.0)
    chk("风扇取最大", p.get("fan_rpm") == 1820)
    chk("CPU/GPU 不串味", "Radeon" not in (p.get("cpu_temp_src") or ""))
    chk("GPU 频率取 Core 而非显存", p.get("gpu_freq_mhz") == 2413)
    chk("GPU 频率来源可追溯", "Radeon" in (p.get("gpu_freq_src") or ""))
    chk("CPU 的 MHz 不串成 GPU 频率", p.get("gpu_freq_mhz") != 4127)

    # ---- 解析器：AIDA64 式「标签, 值」 ----
    a = _parse_entries([
        ("CPU Package", "55.0 °C"),
        ("CPU Package", "65.0 W"),
        ("GPU 1", "50.0 °C"),
        ("Fan #1", "1200 RPM"),
        ("Motherboard", "35.0 °C"),
    ])
    chk("AIDA64 式 CPU 温度", a.get("cpu_temp_c") == 55.0)
    chk("AIDA64 式风扇", a.get("fan_rpm") == 1200)
    chk("主板温度不算 CPU", a.get("cpu_temp_c") != 35.0)

    # ---- GPU 频率：单位换算与串味防护 ----
    g = _parse_entries([
        ("GPU 1", "50.0 °C"),
        ("GPU Clock", "1.85 GHz"),
        ("CPU Core #1", "5091.8 MHz"),
        ("Bus Speed", "99.8 MHz"),
    ])
    chk("GHz 换算成 MHz", g.get("gpu_freq_mhz") == 1850)
    chk("CPU/总线频率不冒充 GPU 频率", g.get("gpu_freq_mhz") not in (5092, 100))
    chk("0 MHz 被拦", "gpu_freq_mhz" not in _parse_entries([("GPU Clock", "0.0 MHz")]))

    # ---- 异常值必须被拦 ----
    bad = _parse_entries([("CPU Package", "999.0 °C"), ("Fan #1", "0 RPM"),
                          ("CPU Package", "0.0 W")])
    chk("999℃ 被拦", "cpu_temp_c" not in bad)
    chk("0 RPM 被拦", "fan_rpm" not in bad)
    chk("0 W 仍可用（空闲真实值）", bad.get("cpu_power_w") == 0.0)

    # ---- 实例名解析 ----
    luid, eng = _split_instance(
        "pid_1234_luid_0x00000000_0x0000C6BF_phys_0_eng_0_engtype_3D")
    chk("实例名取 luid", luid == "0x00000000_0x0000c6bf")
    chk("实例名取引擎", eng == "3d")
    _, eng2 = _split_instance("pid_1_luid_0x0_0x1_phys_0_eng_0_engtype_Compute_0")
    chk("引擎尾号被剥掉", eng2 == "compute")

    # ---- ACPI 热区：实例名归一化 + 活体检测 ----
    chk("热区名归一化", _tz_name("\\_tz.tz00") == "tz00")
    chk("热区名兜底", _tz_name("tz10") == "tz10")

    # 固件返回常量：3 分钟纹丝不动 -> 必须判死，绝不当温度给出
    tc = _Thermal()
    for i in range(40):
        tc.observe({"tz00": {"c": 27.85, "k": 301.0}}, now=1000.0 + i * 5.0)
    chk("常量热区被判死", "tz00" in tc.dead)
    chk("常量热区不给温度", tc.pick() == (None, ""))
    chk("常量状态可上报", tc.state() == "constant")

    # 活传感器：跟随负载起伏 -> 采用，来源里带热区名
    tl = _Thermal()
    for i, v in enumerate([30.0, 33.5, 41.0, 52.0, 58.5, 47.0, 39.5, 34.0]):
        tl.observe({"tz00": {"c": v, "k": v + 273.15}}, now=2000.0 + i * 5.0)
    got, src = tl.pick()
    chk("活热区被采用", got == 34.0 and src == "acpi:tz00")
    chk("活体状态可上报", tl.state() == "live")

    # 多个活热区同时存在：取最热的那个（机箱内 CPU 区通常最高）
    tm = _Thermal()
    for i, (a, b_) in enumerate([(0.0, 0.0), (10.0, 20.0)] * 3):
        tm.observe({"tz00": {"c": 30.0 + a, "k": 0},
                    "tz10": {"c": 40.0 + b_, "k": 0}}, now=3000.0 + i * 5.0)
    chk("多热区取最高", tm.pick() == (60.0, "acpi:tz10"))

    # 读不到时不能崩，也不能给出 0 ℃
    te = _Thermal()
    te.observe({}, now=4000.0)
    chk("空读数安全", te.pick() == (None, "") and te.state() == "unavailable")

    # ---- 真机 ----
    b = read_bundle(force=True)
    z = acpi_zones()
    print("== 真机 bundle ==")
    print(json.dumps({k: b[k] for k in ("bridge_online", "bridge_provider",
                                        "cpu", "gpu", "fan", "diag")},
                     ensure_ascii=False, indent=1))
    print("\n== ACPI 热区 ==")
    print(json.dumps(_THERM.report(), ensure_ascii=False, indent=1))
    chk("ACPI 热区可枚举（非 Windows 跳过）", bool(z) or not IS_WIN)
    print("\n== 断言 ==")
    for name, ok in cases:
        print("  [%s] %s" % ("OK" if ok else "FAIL", name))
        ok_all = ok_all and ok
    return ok_all


def main():
    if "--selftest" in sys.argv:
        return 0 if _selftest() else 1
    if "--diag" in sys.argv:
        print(json.dumps(diag(), ensure_ascii=False, indent=1))
        return 0
    if "--loop" in sys.argv:
        n = int(sys.argv[sys.argv.index("--loop") + 1])
        for _ in range(n):
            b = read_bundle(force=True)
            g = b["gpu"]
            print("gpu %5.1f%%  src=%-5s temp=%-5s vram=%sMB  cpu_temp=%s  fan=%s"
                  % (g["usage"] if g["usage"] is not None else -1,
                     g["usage_src"] or "-",
                     g["temp_c"], g["vram_used_mb"],
                     b["cpu"]["temp_c"], b["fan"]["rpm"]))
            time.sleep(1.0)
        return 0
    print(json.dumps(read_bundle(force=True), ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
