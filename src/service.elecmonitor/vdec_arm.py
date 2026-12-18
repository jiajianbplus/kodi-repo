# -*- coding: utf-8 -*-
"""ARM 平台（Amlogic）VDEC 解码占用取数。

**只在 ARM 上被 collector 引入**：x86 与 Windows 既不 import 本模块，也不会把
它的结果写进 /api/metrics，那两台的 GPU 卡仍走各自的真实计数器。

取数来源（CoreELEC 21.3 / Amlogic g12b，CoreELEC 盒子 与 ARM 盒子 同款内核）：
  · /sys/class/vdec/vdec_status         每通道的 frame/drop/err 计数、设备名
  · /sys/kernel/debug/vdec_profile/event  逐次 run / cb 事件（微秒时间戳）
  · /sys/kernel/debug/clk/hevc_mux/clk_rate  HEVC 解码时钟

占用的算法与参考实现一致：同一帧从 run 到 cb 的耗时就是这一帧的解码器工作时间；
把最近 6 个采样窗口里该通道的单帧耗时取平均，乘上实测解码帧率，再折成
「1000ms 里用掉了百分之几」，就是环里的百分比。窗口之间用事件序列重叠去重，
避免同一批事件被重复计入。

读不到（没在播、软解、debugfs 没挂）就返回空值，界面显 —，绝不补 0。
"""
import re

VDEC_STATUS = '/sys/class/vdec/vdec_status'
VDEC_EVENT = '/sys/kernel/debug/vdec_profile/event'
HEVC_CLK = '/sys/kernel/debug/clk/hevc_mux/clk_rate'

# 单次最多读事件文件尾部这么多字节：它是环形缓冲区，播久了能到几十 MB，
# 每秒整读一次既慢又没必要；尾部足够覆盖两个采样窗口。
EVENT_TAIL = 262144

STATUS_RE = re.compile(r'(?m)^vdec channel (\d+) statistics:\s*$')
EVENT_RE = re.compile(r'^\[([^:\]]+):(\d+)\]\s+(\d+)\s+us\s*:\s*(.*?)\s*\(([^)]*)\)\s*$')

DECODER_CODEC = {
    # Dolby Vision 的双层解码器：BL/EL 都是 HEVC
    'dvbldec': 'HEVC',
    'dveldec': 'HEVC',
    'ammvdec_h264': 'H.264',
    'ammvdec_h265': 'HEVC',
    'ammvdec_vp9': 'VP9',
    'ammvdec_av1': 'AV1',
    'ammvdec_mpeg12': 'MPEG-2',
    'ammvdec_mpeg4': 'MPEG-4',
    'ammvdec_mjpeg': 'MJPEG',
}

WINDOWS = 6          # 平均多少个采样窗口（1Hz 采样 → 约 6 秒）


def _read(path, tail=0):
    """读文本文件；tail > 0 时只保留尾部，并丢掉可能被截断的首行。

    debugfs 里的文件是 seq_file：**不支持 seek**（seek 会 Errno 22），
    只能从头读。所以这里流式读完、在内存里滚动保留尾部，占用有界。
    """
    try:
        with open(path, 'rb') as fh:
            if not tail:
                return fh.read().decode('utf-8', 'replace')
            buf = bytearray()
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                buf += chunk
                if len(buf) > tail * 2:
                    del buf[:len(buf) - tail]
        data = bytes(buf[-tail:]) if len(buf) > tail else bytes(buf)
        if len(buf) > tail:
            nl = data.find(b'\n')
            if nl >= 0:
                data = data[nl + 1:]
        return data.decode('utf-8', 'replace')
    except (IOError, OSError):
        return ''


def channels(text=None):
    """vdec_status → {channel: {字段: 值}}；空闲时文件里只有 'No vdec.'。"""
    if text is None:
        text = _read(VDEC_STATUS)
    parts = STATUS_RE.split(text)
    out = {}
    for i in range(1, len(parts) - 1, 2):
        try:
            ch = int(parts[i])
        except ValueError:
            continue
        fields = {}
        for line in parts[i + 1].splitlines():
            if ':' in line:
                key, val = line.split(':', 1)
                fields[key.strip()] = val.strip()
        out[ch] = fields
    return out


def events(text=None):
    if text is None:
        text = _read(VDEC_EVENT, EVENT_TAIL)
    out = []
    for line in text.splitlines():
        m = EVENT_RE.match(line)
        if not m:
            continue
        try:
            out.append((m.group(1), int(m.group(2)), int(m.group(3)),
                        m.group(4), m.group(5)))
        except ValueError:
            continue
    return out


def overlap(previous, current):
    """两次采样之间事件序列的重叠条数（新窗口里有多少条是上一窗口就有的）。"""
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


def codec_name(device):
    device = (device or '').strip()
    if device in DECODER_CODEC:
        return DECODER_CODEC[device]
    for key, val in DECODER_CODEC.items():
        if device.startswith(key):
            return val
    return ''


def clock_mhz(path=HEVC_CLK):
    try:
        return int(round(int(_read(path).strip()) / 1000000.0))
    except (TypeError, ValueError):
        return None


def _num(fields, key):
    val = (fields or {}).get(key, '')
    return int(val) if val.isdecimal() else None


class Probe(object):
    """有状态的采样器：帧计数差分求帧率，事件配对求单帧耗时。"""

    def __init__(self, windows=WINDOWS):
        self.windows = windows
        self.session = None
        self.counter = None
        self.last_events = []
        self.samples = []
        self.last = {}

    def reset(self):
        self.counter = None
        self.last_events = []
        self.samples = []

    def update(self, session, now, status_text=None, event_text=None, clock_path=HEVC_CLK):
        """session：当前播放的唯一标识（换了片/暂停/停止都要变），None 表示不在解码。"""
        status = channels(status_text)
        primary = status.get(0) or {}
        info = {
            'dropped': _num(primary, 'drop count'),
            'errors': _num(primary, 'fra err count'),
            'device': primary.get('device name', ''),
            'codec': codec_name(primary.get('device name', '')),
            'load': None,
            'fps': None,
            'mhz': None,
            'channels': sorted(status.keys()),
            'new': False,
        }
        if not status:
            if self.session is not None:
                info['new'] = True
            self.session = None
            self.reset()
            return info

        if session != self.session:
            self.session = session
            self.reset()
            info['new'] = True
        if not session:
            return info

        frames = _num(primary, 'frame count')
        if frames is None:
            return info
        old = self.counter
        self.counter = (frames, now)
        if old is None:
            return info
        if frames < old[0] or now <= old[1]:
            self.reset()
            info['new'] = True
            return info

        dt = now - old[1]
        df = frames - old[0]
        if dt <= 0:
            return info
        fps = df / dt
        info['fps'] = round(fps, 1)
        if df <= 0:
            # 暂停时帧计数不动：保留上一窗口的结论，别把 0 当成真的没占用
            for key in ('load', 'mhz'):
                if key in self.last:
                    info[key] = self.last[key]
            return info

        batch = events(event_text)
        skip = overlap(self.last_events, batch)
        self.last_events = batch

        pending = {}
        sample = {}
        for pos, (decoder, channel, stamp, event, context) in enumerate(batch):
            key = (decoder, channel, context)
            if event == 'run':
                pending[key] = stamp
            elif event == 'cb' and key in pending:
                spent = stamp - pending.pop(key)
                if pos >= skip and spent > 0:
                    sample.setdefault((decoder, channel), []).append(spent)
        self.samples.append(sample)
        while len(self.samples) > self.windows:
            del self.samples[0]

        keys = set()
        for window in self.samples:
            keys.update(window.keys())
        measured = []
        for decoder, channel in sorted(keys, key=lambda k: (k[1], k[0])):
            if channel not in status:
                continue
            times = []
            for window in self.samples:
                times.extend(window.get((decoder, channel), ()))
            if not times:
                continue
            ms = sum(times) / len(times) / 1000.0
            measured.append({'channel': channel, 'decoder': decoder, 'ms': round(ms, 2)})
        info['measured'] = measured

        # Dolby Vision 的 P7/P8 是双层解码：BL(dvbldec) 与 EL(dveldec) 各占一个
        # 通道，每帧的总解码时间要按通道累加；单层片就只有一条，累加等于本身。
        total_ms = sum(item['ms'] for item in measured) if measured else None
        if total_ms is not None and len(measured) <= 2 and 0 < fps * total_ms <= 1000:
            # 1000ms 的帧预算里，解码器实际占了多少 → 百分比
            info['load'] = round(fps * total_ms / 10.0, 1)
        mhz = clock_mhz(clock_path)
        if mhz:
            info['mhz'] = mhz
            self.last['mhz'] = mhz
        if info['load'] is not None:
            self.last['load'] = info['load']
        return info
