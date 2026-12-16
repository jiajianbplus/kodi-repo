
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
import sys
import json
import time
import glob
from collections import deque

# 使用 xbmcvfs.translatePath 兼容 Kodi 19+
LOCK_FILE_PATH = os.path.join(xbmcvfs.translatePath('special://temp/'), 'informat_script.lock')

def is_already_running():
    """检查是否已有实例通过文件锁运行"""
    if os.path.exists(LOCK_FILE_PATH):
        try:
            with open(LOCK_FILE_PATH, 'r') as f:
                old_pid = int(f.read().strip())
            # 检查旧 PID 是否还在运行
            # os.kill(pid, 0) 不会发送信号，仅用于检查进程是否存在
            os.kill(old_pid, 0)
            return True
        except (OSError, ValueError, ProcessLookupError):
            # 如果进程不存在或文件格式错误，说明是残留锁文件，清理它
            try:
                os.remove(LOCK_FILE_PATH)
            except:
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
    except:
        pass

def read_sys_file(filepath):
    try:
        with open(filepath, 'r') as f:
            return f.readline().strip()
    except Exception:
        return None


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


QUALITY_MODE_MAP = {
    '0': '标准',
    '1': '增强',
    '2': '极致',
}

def sync_quality_mode():
    """通过 JSON-RPC 读取 videoscreen.hadesqualitypreset，并同步 Skin 字符串 qualitymode。"""
    mode = ''
    try:
        rpc = ('{"jsonrpc":"2.0","method":"Settings.GetSettingValue",'
               '"params":{"setting":"videoscreen.hadesqualitypreset"},"id":1}')
        response = xbmc.executeJSONRPC(rpc)
        data = json.loads(response)
        value = data.get('result', {}).get('value')
        if value is not None:
            mode = QUALITY_MODE_MAP.get(str(value).strip(), '')
    except Exception as e:
        xbmc.log('[script.informat] Error syncing qualitymode: {}'.format(e), xbmc.LOGERROR)

    try:
        if mode:
            xbmc.executebuiltin('Skin.SetString(qualitymode,{})'.format(mode))
        else:
            xbmc.executebuiltin('Skin.SetString(qualitymode,"")')
    except Exception as e:
        xbmc.log('[script.informat] Error setting qualitymode skin string: {}'.format(e), xbmc.LOGERROR)

def main():
    # 1. 单实例检查
    if is_already_running():
        xbmc.log('[script.informat] Another instance is already running. Exiting.', xbmc.LOGINFO)
        return
    
    # 2. 创建锁
    create_lock()

    # 同步画质预设到皮肤字符串 qualitymode
    sync_quality_mode()
    
    try:
        monitor = xbmc.Monitor()
        
        last_cpu = ""
        last_min = ""
        last_max = ""
        last_avg = ""
        last_aml = ""
        last_net = ""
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

        # 初始化网络变量为 0.0
        xbmc.executebuiltin('Skin.SetString(netmbps,0.0)')
        # 启动时清空上一轮残留的晶晨读数
        xbmc.executebuiltin('SetProperty(hades.dv.gpu,,home)')
        xbmc.executebuiltin('SetProperty(hades.dv.headroom,,home)')
        xbmc.executebuiltin('Skin.SetString(cpuperusage,)')
        xbmc.executebuiltin('SetProperty(hades.sys.gpu,,home)')

        try:
            videofps_raw = xbmc.getInfoLabel('Player.Process(videofps)')
            aa = int(round(float(videofps_raw))) if videofps_raw else 0
        except Exception as e:
            xbmc.log('[script.informat] Error reading videofps: {}'.format(e), xbmc.LOGERROR)
            aa = 0

        while True:
            # 退出条件：playerprocessinfo 和 videoosd 都不可见
            is_proc_info = xbmc.getCondVisibility('Window.IsVisible(playerprocessinfo)')
            is_video_osd = xbmc.getCondVisibility('Window.IsVisible(videoosd)')
            
            if not (is_proc_info or is_video_osd):
                break
                
            # --- Logic 1: CPU Usage ---
            try:
                cpu_raw = xbmc.getInfoLabel('System.CpuUsage')
                cores = re.findall(r'#\d+:\s*(\d+)(?:\.\d+)?%', cpu_raw)
                if cores:
                    curr_cpu = ' | '.join(cores)
                    if curr_cpu != last_cpu:
                        xbmc.executebuiltin('Skin.SetString(cpuperusage,{})'.format(curr_cpu))
                        last_cpu = curr_cpu
            except Exception as e:
                xbmc.log('[script.informat] Error in Logic 1: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 2: Nits Data ---
            try:
                min_raw = xbmc.getInfoLabel('Window(Home).Property(sidedata.rpu.l1.min_nits)')
                if min_raw:
                    curr_min = "{:.4f}".format(float(min_raw))
                    if curr_min != last_min:
                        xbmc.executebuiltin('Skin.SetString(l1minnits,{})'.format(curr_min))
                        last_min = curr_min
                        
                max_raw = xbmc.getInfoLabel('Window(Home).Property(sidedata.rpu.l1.max_nits)')
                if max_raw:
                    curr_max = str(int(round(float(max_raw))))
                    if curr_max != last_max:
                        xbmc.executebuiltin('Skin.SetString(l1maxnits,{})'.format(curr_max))
                        last_max = curr_max
                        
                avg_raw = xbmc.getInfoLabel('Window(Home).Property(sidedata.rpu.l1.avg_nits)')
                if avg_raw:
                    curr_avg = str(int(round(float(avg_raw))))
                    if curr_avg != last_avg:
                        xbmc.executebuiltin('Skin.SetString(l1avgnits,{})'.format(curr_avg))
                        last_avg = curr_avg
            except Exception as e:
                xbmc.log('[script.informat] Error in Logic 2: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 3: AML FPS ---
            try:
                fps_content = read_sys_file('/sys/class/video/fps_info')
                bb = 0
                if fps_content:
                    match = re.search(r'drop_fps:\s*(?:0x)?([0-9a-fA-F]+)', fps_content)
                    if match:
                        bb = int(match.group(1), 16)
                
                diff = aa - bb
                curr_aml = "{} | {} | {} fps".format(aa, bb, diff)
                if curr_aml != last_aml:
                    xbmc.executebuiltin('Skin.SetString(amlfps,{})'.format(curr_aml))
                    last_aml = curr_aml
            except Exception as e:
                xbmc.log('[script.informat] Error in Logic 3: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 4: Network Traffic (MB/s) ---
            try:
                current_total_bytes = 0
                with open('/proc/net/dev', 'r') as f:
                    for line in f:
                        parts = line.split(':')
                        if len(parts) == 2:
                            iface = parts[0].strip()
                            if iface.startswith('eth') or iface.startswith('wlan'):
                                stats = parts[1].split()
                                if stats:
                                    current_total_bytes += int(stats[0])
                
                if first_net_read:
                    last_total_bytes = current_total_bytes
                    first_net_read = False
                else:
                    bytes_diff = current_total_bytes - last_total_bytes
                    last_total_bytes = current_total_bytes
                    
                    if bytes_diff < 0:
                        bytes_diff = 0
                        
                    mbps_val = bytes_diff / (1024.0 * 128.0)
                    curr_net_str = "{:.1f}".format(mbps_val)
                    
                    if curr_net_str != last_net:
                        xbmc.executebuiltin('Skin.SetString(netmbps,{})'.format(curr_net_str))
                        last_net = curr_net_str
            except Exception as e:
                xbmc.log('[script.informat] Error in Logic 4: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 5: 晶晨单帧耗时 / 单帧余量 ---
            estimated_load = None
            try:
                media_key = xbmc.getInfoLabel('Player.FileNameAndPath') or ''
                if xbmc.getCondVisibility('Player.Playing'):
                    primary_ms, headroom, estimated_load = aml_profile.update(media_key)
                else:
                    aml_profile.reset()
                    primary_ms, headroom, estimated_load = None, None, None
                current_primary_str = "{:.2f}".format(primary_ms) if primary_ms is not None else ""
                current_headroom_str = "{:.2f}".format(headroom) if headroom is not None else ""
                if current_primary_str != last_dv_gpu_str:
                    xbmc.executebuiltin('SetProperty(hades.dv.gpu,{},home)'.format(current_primary_str))
                    last_dv_gpu_str = current_primary_str
                if current_headroom_str != last_dv_headroom_str:
                    xbmc.executebuiltin('SetProperty(hades.dv.headroom,{},home)'.format(current_headroom_str))
                    last_dv_headroom_str = current_headroom_str
            except Exception as e:
                xbmc.log('[script.informat] Error in Amlogic decode timing logic: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 6: 晶晨 CPU 占用率 / VDEC 估算占用（覆盖 Logic 1 的 cpuperusage）---
            try:
                cpu_usage = aml_system.update()
                current_cpu_str = str(cpu_usage) if cpu_usage is not None else "0"
                current_gpu_str = str(round(estimated_load)) if estimated_load is not None else ""
                if current_cpu_str != last_cpu_str:
                    xbmc.executebuiltin('Skin.SetString(cpuperusage,{})'.format(current_cpu_str))
                    last_cpu_str = current_cpu_str
                if current_gpu_str != last_gpu_str:
                    xbmc.executebuiltin('SetProperty(hades.sys.gpu,{},home)'.format(current_gpu_str))
                    last_gpu_str = current_gpu_str
            except Exception as e:
                xbmc.log('[script.informat] Error in Amlogic system usage logic: {}'.format(e), xbmc.LOGERROR)

            # --- Logic 7: 显示器名称（hdmidevice，CoreELEC / LibreELEC 分流）---
            try:
                curr_device = get_display_device()
                if curr_device and curr_device != last_device:
                    xbmc.executebuiltin('Skin.SetString(hdmidevice,{})'.format(curr_device))
                    last_device = curr_device
            except Exception as e:
                xbmc.log('[script.informat] Error in display device logic: {}'.format(e), xbmc.LOGERROR)

            if monitor.waitForAbort(1.0):
                break

    finally:
        # 3. 无论正常退出还是异常，都确保删除锁文件
        remove_lock()
        xbmc.log('[script.informat] Script finished and lock removed.', xbmc.LOGINFO)

if __name__ == '__main__':
    main()