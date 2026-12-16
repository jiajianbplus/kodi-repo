
# ---- 运行前自检（纯本地，不联网）----
try:
    import _bootcheck as _bc
    if not _bc.ok():
        import sys as _sys
        _sys.exit(0)
except SystemExit:
    raise
except Exception:
    import sys as _sys
    _sys.exit(0)
# ---- 自检结束 ----
import xbmc
import xbmcvfs
import re
import os
import time
import glob
from collections import deque

# 定义锁文件路径，使用 xbmcvfs 兼容 Kodi 19+
LOCK_FILE_PATH = os.path.join(xbmcvfs.translatePath('special://temp/'), 'informat_script.lock')

def is_already_running():
    """检查是否已有实例通过文件锁运行"""
    if os.path.exists(LOCK_FILE_PATH):
        try:
            with open(LOCK_FILE_PATH, 'r') as f:
                old_pid = int(f.read().strip())
            # os.kill(pid, 0) 不发送信号，仅检查进程是否存在
            os.kill(old_pid, 0)
            return True
        except (OSError, ValueError, ProcessLookupError):
            # 进程不存在或文件格式错误，说明是残留锁文件，清理它
            try:
                os.remove(LOCK_FILE_PATH)
            except Exception:
                pass
    return False

def create_lock():
    """创建锁文件并写入当前 PID"""
    try:
        with open(LOCK_FILE_PATH, 'w') as f:
            f.write(str(os.getpid()))
    except Exception as e:
        xbmc.log('[script.informat] Failed to create lock file: {}'.format(e), xbmc.LOGERROR)

def remove_lock():
    """删除锁文件"""
    try:
        if os.path.exists(LOCK_FILE_PATH):
            os.remove(LOCK_FILE_PATH)
    except Exception:
        pass

def get_drop_fps():
    """
    读取 /sys/class/video/fps_info 文件，
    提取 drop_fps: 后面的十六进制数字并转换为十进制整数。
    """
    try:
        with open('/sys/class/video/fps_info', 'r') as f:
            content = f.read()
            match = re.search(r'drop_fps:\s*(?:0x)?([0-9a-fA-F]+)', content, re.IGNORECASE)
            if match:
                hex_str = match.group(1)
                return int(hex_str, 16)
    except Exception:
        pass
    return 0


# --- 晶晨解码耗时/余量相关（移植自 service.le.monitor）---
VDEC_STATUS_PATH = '/sys/class/vdec/vdec_status'
VDEC_EVENT_PATH = '/sys/kernel/debug/vdec_profile/event'
VDEC_EVENT = re.compile(r'^\[([^:\]]+):(\d+)\]\s+(\d+)\s+us\s*:\s*(.*?)\s*\(([^)]*)\)\s*$')


def _read_text(path):
    try:
        with open(path, 'r') as f:
            return f.read()
    except Exception:
        return ''


def amlogic_decoder_status():
    """解析 /sys/class/vdec/vdec_status，返回 {通道号: {字段: 值}}"""
    parts = re.split(r'(?m)^vdec channel (\d+) statistics:', _read_text(VDEC_STATUS_PATH))
    channels = {}
    for channel, block in zip(parts[1::2], parts[2::2]):
        channels[int(channel)] = dict(
            (key.strip(), value.strip())
            for key, sep, value in (line.partition(':') for line in block.splitlines()) if sep
        )
    return channels


def vdec_event_overlap(previous, current):
    """找出上一次日志尾部与本次头部重复的事件数，避免跨秒重复计数"""
    if previous == current:
        return len(current)
    for count in range(min(len(previous), len(current)), 2, -1):
        old = previous[-count:]
        new = current[:count]
        shift = new[0][2] - old[0][2]
        if all(a[:2] == b[:2] and a[3:] == b[3:] and b[2] - a[2] == shift
               for a, b in zip(old, new)):
            return count
    return 0


def vdec_events():
    events = []
    for line in _read_text(VDEC_EVENT_PATH).splitlines():
        match = VDEC_EVENT.fullmatch(line)
        if match:
            events.append((match.group(1), int(match.group(2)), int(match.group(3)),
                           match.group(4), match.group(5)))
    return events


class AmlogicFrameProfile:
    """按秒采样解码帧计数与 vdec 事件，估算单帧耗时和余量"""
    def __init__(self):
        self.media_key = None
        self.previous_counter = None
        self.previous_events = []
        self.samples = deque(maxlen=6)

    def reset(self):
        self.previous_counter = None
        self.previous_events = []
        self.samples.clear()

    def update(self, media_key):
        status = amlogic_decoder_status()
        primary = status.get(0, {})
        decoder = xbmc.getInfoLabel('Player.Process(videodecoder)') or ''
        if not decoder.startswith('am-') or not primary:
            self.reset()
            return None, None, None
        if media_key != self.media_key:
            self.media_key = media_key
            self.reset()

        frames_raw = primary.get('frame count', '')
        if not frames_raw.isdecimal():
            return None, None, None
        frames = int(frames_raw)
        now = time.monotonic()
        old = self.previous_counter
        self.previous_counter = frames, now
        if old is None or frames < old[0] or now <= old[1]:
            if old is not None and frames < old[0]:
                self.previous_events = []
                self.samples.clear()
            return None, None, None

        fps = (frames - old[0]) / (now - old[1])
        if not 0 < fps <= 240:
            self.previous_events = []
            self.samples.clear()
            return None, None, None

        events = vdec_events()
        overlap = vdec_event_overlap(self.previous_events, events)
        self.previous_events = events
        pending = {}
        sample = {}
        for pos, (decoder_name, channel, timestamp, event, context) in enumerate(events):
            key = decoder_name, channel, context
            if event == 'run':
                pending[key] = timestamp
            elif event == 'cb' and key in pending:
                elapsed = timestamp - pending.pop(key)
                if pos >= overlap and elapsed > 0:
                    sample.setdefault((decoder_name, channel), []).append(elapsed)
        self.samples.append(sample)

        primary_ms = None
        keys = {key for window in self.samples for key in window}
        for decoder_name, channel in keys:
            times = [t for window in self.samples for t in window.get((decoder_name, channel), ())]
            if not times or channel not in status:
                continue
            average_ms = sum(times) / len(times) / 1000
            if decoder_name.startswith('ammvdec_') and channel == 0:
                primary_ms = average_ms
        estimated_load = None
        if primary_ms is not None and len(status) == 1 and 0 < fps * primary_ms <= 1000:
            estimated_load = round(fps * primary_ms / 10, 1)
        if primary_ms is None:
            return None, None, None
        return primary_ms, 1000 / fps - primary_ms, estimated_load


# --- 晶晨 CPU 占用率相关（移植自 service.le.monitor）---
PROC_STAT_PATH = '/proc/stat'


class AmlogicSystemStats:
    """按秒采样 /proc/stat，计算 CPU 占用率"""
    def __init__(self):
        self.previous = None

    def reset(self):
        self.previous = None

    def update(self):
        lines = _read_text(PROC_STAT_PATH).splitlines()
        cpu = list(map(int, lines[0].split()[1:9])) if lines else []
        now = time.monotonic()
        total = sum(cpu)
        idle = cpu[3] + cpu[4] if len(cpu) >= 5 else 0
        old = self.previous
        self.previous = now, total, idle

        cpu_usage = None
        if old and total > old[1]:
            usage = 100 * (1 - (idle - old[2]) / (total - old[1]))
            cpu_usage = max(0, min(100, round(usage)))

        return cpu_usage


# --- 显示器名称识别（移植自 service.le.monitor，区分 CoreELEC / LibreELEC）---
def _sys_read_text(path):
    """读取 sysfs 文本文件并去除首尾空白，失败返回空串"""
    try:
        with open(path, 'r') as f:
            return f.read().strip()
    except Exception:
        return ''


def edid_display_name(edid):
    """从 EDID 数据中解析显示器产品名（Display Product Name 描述符）"""
    if not edid.startswith(b"\x00\xff\xff\xff\xff\xff\xff\x00"):
        return ""
    for offset in range(54, 126, 18):
        block = edid[offset:offset + 18]
        if len(block) == 18 and block[:5] == b"\x00\x00\x00\xfc\x00":
            name = block[5:].split(b"\n", 1)[0].strip(b" \x00").decode("ascii", "replace")
            if name:
                return name
    return ""


def _display_platform():
    """读取 /etc/os-release 与 device-tree，返回 (coreelec, amlogic)"""
    release = _sys_read_text('/etc/os-release')
    coreelec = bool(re.search(r'^ID="?coreelec"?$', release, re.M))
    amlogic = coreelec and 'amlogic' in _sys_read_text('/proc/device-tree/compatible').lower()
    return coreelec, amlogic


def libreelec_display_device(preferred=""):
    """LibreELEC 方式：扫描 /sys/class/drm 下已连接的连接器，读取其 EDID 名称"""
    connected = [e for e in glob.glob('/sys/class/drm/card*-*')
                 if _sys_read_text(os.path.join(e, 'status')) == 'connected']
    enabled = [e for e in connected
               if _sys_read_text(os.path.join(e, 'enabled')) == 'enabled']
    candidates = enabled or connected
    matched = [e for e in candidates if os.path.basename(e).partition('-')[2] == preferred]
    selected = matched or candidates
    if len(selected) != 1:
        return ""
    connector = os.path.basename(selected[0]).partition('-')[2]
    try:
        with open(os.path.join(selected[0], 'edid'), 'rb') as f:
            edid = f.read()
    except Exception:
        return connector
    name = edid_display_name(edid)
    return "{} > {}".format(connector, name) if name else connector


def coreelec_amlogic_display_device(hdmi='/sys/class/amhdmitx/amhdmitx0'):
    """CoreELEC 方式：从 amhdmitx0/rawedid（十六进制文本）解析显示器名称"""
    if _sys_read_text(os.path.join(hdmi, 'hpd_state')) != '1':
        return ""
    try:
        with open(os.path.join(hdmi, 'rawedid'), 'r') as f:
            raw = f.read().strip()
        name = edid_display_name(bytes.fromhex(raw))
    except Exception:
        name = ""
    return "HDMI > {}".format(name) if name else "HDMI"


def get_display_device():
    """按平台分流：CoreELEC+Amlogic 走 amhdmitx，其余（LibreELEC）走 DRM"""
    coreelec, amlogic = _display_platform()
    if amlogic:
        value = coreelec_amlogic_display_device()
        if value:
            return value
    preferred = xbmc.getInfoLabel('Window(Home).Property(hades.out.connector)') or ''
    return libreelec_display_device(preferred)


def main():
    # 1. 单实例检查
    if is_already_running():
        xbmc.log('[script.informat] Another instance is already running. Exiting.', xbmc.LOGINFO)
        return
    
    # 2. 创建锁
    create_lock()
    
    try:
        monitor = xbmc.Monitor()
        last_info_str = ""
        
        # 网络监控相关变量
        last_net_str = ""
        last_total_bytes = 0
        first_net_read = True

        # 晶晨解码耗时/余量相关变量
        aml_profile = AmlogicFrameProfile()
        last_dv_gpu_str = None
        last_dv_headroom_str = None

        # 晶晨 CPU/GPU 占用率相关变量
        aml_system = AmlogicSystemStats()
        last_cpu_str = None
        last_gpu_str = None

        # 显示器名称相关变量
        last_device = None

        # 启动时将之前的网络结果清零
        xbmc.executebuiltin('Skin.SetString(netmbps,0.0)')
        # 启动时清空上一轮残留的解码读数
        xbmc.executebuiltin('SetProperty(hades.dv.gpu,,home)')
        xbmc.executebuiltin('SetProperty(hades.dv.headroom,,home)')
        xbmc.executebuiltin('Skin.SetString(cpuperusage,)')
        xbmc.executebuiltin('SetProperty(hades.sys.gpu,,home)')

        # 持续循环，直到 Kodi 请求退出或满足退出条件
        while not monitor.abortRequested():
            # 获取两个窗口的可见状态
            is_process_info_visible = xbmc.getCondVisibility('Window.IsVisible(playerprocessinfo)')
            is_video_osd_visible = xbmc.getCondVisibility('Window.IsVisible(videoosd)')
            
            # 退出条件：当两个窗口的值全部为“否”时，立即退出关闭脚本
            if not is_process_info_visible and not is_video_osd_visible:
                break
                
            # 执行条件：在 playerprocessinfo 或 videoosd 的值为“真”的前提下
            if is_process_info_visible or is_video_osd_visible:
                
                # --- 逻辑1：AML FPS 监控 ---
                try:
                    videofps_raw = xbmc.getInfoLabel('Player.Process(videofps)')
                    aa = round(float(videofps_raw)) if videofps_raw else 0
                    bb = get_drop_fps()
                    diff = aa - bb
                    current_info_str = f"{aa} | {bb} | {diff} fps"
                    
                    if current_info_str != last_info_str:
                        xbmc.executebuiltin(f'Skin.SetString(amlfps,{current_info_str})')
                        last_info_str = current_info_str
                except Exception as e:
                    xbmc.log('[script.informat] Error in FPS logic: {}'.format(e), xbmc.LOGERROR)

                # --- 逻辑2：网络流量监控 (MB/s) ---
                try:
                    current_total_bytes = 0
                    with open('/proc/net/dev', 'r') as f:
                        for line in f:
                            parts = line.split(':')
                            if len(parts) == 2:
                                iface = parts[0].strip()
                                # 匹配 eth* 和 wlan* 接口
                                if iface.startswith('eth') or iface.startswith('wlan'):
                                    stats = parts[1].split()
                                    if stats:
                                        # 提取第一个数字（接收字节数）
                                        current_total_bytes += int(stats[0])
                    
                    if first_net_read:
                        # 第一次读取只记录基准值，不计算差值
                        last_total_bytes = current_total_bytes
                        first_net_read = False
                    else:
                        bytes_diff = current_total_bytes - last_total_bytes
                        last_total_bytes = current_total_bytes
                        
                        # 防止计数器溢出或重置导致的负数
                        if bytes_diff < 0:
                            bytes_diff = 0
                            
                        # 转换为兆字节 (MB)，保留一位小数
                        mbps_val = bytes_diff / (1024.0 * 128.0)
                        current_net_str = f"{mbps_val:.1f}"
                        
                        if current_net_str != last_net_str:
                            xbmc.executebuiltin(f'Skin.SetString(netmbps,{current_net_str})')
                            last_net_str = current_net_str
                except Exception as e:
                    xbmc.log('[script.informat] Error in Network logic: {}'.format(e), xbmc.LOGERROR)

                # --- 逻辑3：晶晨单帧耗时 / 单帧余量 ---
                try:
                    estimated_load = None
                    media_key = xbmc.getInfoLabel('Player.FileNameAndPath') or ''
                    if xbmc.getCondVisibility('Player.Playing'):
                        primary_ms, headroom, estimated_load = aml_profile.update(media_key)
                    else:
                        aml_profile.reset()
                        primary_ms, headroom, estimated_load = None, None, None
                    current_primary_str = f"{primary_ms:.2f}" if primary_ms is not None else ""
                    current_headroom_str = f"{headroom:.2f}" if headroom is not None else ""
                    if current_primary_str != last_dv_gpu_str:
                        xbmc.executebuiltin(f'SetProperty(hades.dv.gpu,{current_primary_str},home)')
                        last_dv_gpu_str = current_primary_str
                    if current_headroom_str != last_dv_headroom_str:
                        xbmc.executebuiltin(f'SetProperty(hades.dv.headroom,{current_headroom_str},home)')
                        last_dv_headroom_str = current_headroom_str
                except Exception as e:
                    xbmc.log('[script.informat] Error in Amlogic decode timing logic: {}'.format(e), xbmc.LOGERROR)

                # --- 逻辑4：晶晨 CPU 占用率 / VDEC 估算占用 ---
                try:
                    cpu_usage = aml_system.update()
                    current_cpu_str = str(cpu_usage) if cpu_usage is not None else "0"
                    current_gpu_str = str(round(estimated_load)) if estimated_load is not None else ""
                    if current_cpu_str != last_cpu_str:
                        xbmc.executebuiltin(f'Skin.SetString(cpuperusage,{current_cpu_str})')
                        last_cpu_str = current_cpu_str
                    if current_gpu_str != last_gpu_str:
                        xbmc.executebuiltin(f'SetProperty(hades.sys.gpu,{current_gpu_str},home)')
                        last_gpu_str = current_gpu_str
                except Exception as e:
                    xbmc.log('[script.informat] Error in Amlogic system usage logic: {}'.format(e), xbmc.LOGERROR)

                # --- 逻辑5：显示器名称（hdmidevice，CoreELEC / LibreELEC 分流）---
                try:
                    curr_device = get_display_device()
                    if curr_device and curr_device != last_device:
                        xbmc.executebuiltin('Skin.SetString(hdmidevice,{})'.format(curr_device))
                        last_device = curr_device
                except Exception as e:
                    xbmc.log('[script.informat] Error in display device logic: {}'.format(e), xbmc.LOGERROR)

            # 每秒读取一次，使用 waitForAbort 以优雅响应 Kodi 的退出信号
            if monitor.waitForAbort(1):
                break

    finally:
        # 3. 无论正常退出还是异常，都确保删除锁文件
        remove_lock()
        xbmc.log('[script.informat] Script finished and lock removed.', xbmc.LOGINFO)

if __name__ == '__main__':
    main()