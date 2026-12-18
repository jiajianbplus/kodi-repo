# -*- coding: utf-8 -*-
"""ARM 平台（Amlogic / CoreELEC）的 PPI 取数实现。

**本文件与 x86 的实现（plat_x86.py）互不引用、互不共用**：这里的每个函数都只
读 Amlogic 的内核节点与 Kodi 标签，凡 x86 才有的数据源（hades.* 属性、DRM 原子
状态、SMBIOS、Windows 注册表）在这里一概不出现，读不到就给空 / —。

S922X 机型（CoreELEC 21.3）实测：
  · HDMI 输出 → /sys/class/amhdmitx/amhdmitx0/{config,dv_cap}
  · GPU      → /sys/devices/platform/*bifrost/gpuinfo（型号）、
               /sys/class/mpgpu/cur_freq（频率）；utilization 恒 0，**不当 0% 用**
  · 温度     → 只有 thermal_zone0=soc_thermal，没有独立 GPU 探头，界面标 SoC
  · DV       → Kodi 21.3 原生 Player.Process(video.dovi.*) 有 l1/l5/l6/source，
               没有 l2/l3/l4（那三层只有 Hades 构建才解）
"""
import glob
import re

from ppi_common import (DASH, NA, v, cond, _int, _read_text,
                        _clean, _cap, _row, _mark, _pct, _pct_bar,
                        _play_time, _rate_text, _valid_bits,
                        _chip_marks, ALSA_HW, ALSA_BITS,
                        CHANNELS, CHANNELS_INPUT, AUDIO_CODECS,
                        DEPTH24, DEPTH16)

NAME = 'arm'

# CoreELEC 把视频交给独立视频层，`System.FPS` 只是 GUI 重绘率（实测 0.5~30 乱跳），
# 不等于播放帧率 —— 所以这台机器**不报播放帧率**，「实时帧率」「近 10 秒」显 —，
# 不拿 GUI 数字冒充。
REPORTS_PLAYBACK_FPS = False

# Amlogic 专用节点
CE_HDMI_DIR = '/sys/class/amhdmitx/amhdmitx0'
CE_HDMI_CONFIG = CE_HDMI_DIR + '/config'
CE_DV_CAP = CE_HDMI_DIR + '/dv_cap'
MPGPU_UTIL = '/sys/class/mpgpu/utilization'
MPGPU_FREQ = '/sys/class/mpgpu/cur_freq'
GPUINFO_GLOB = '/sys/devices/platform/*bifrost/gpuinfo'

INFO = {}


def configure(info):
    """ppiinfo 在选定平台后把平台身份证传进来（设备名 / SoC / 内核）。"""
    global INFO
    INFO = info or {}


# ---------------------------------------------------------------- HDMI
def _hdmi():
    """amhdmitx0/config → {vic, colour depth, colourspace, colourimetry, eotf, ...}"""
    out = {}
    for line in _read_text(CE_HDMI_CONFIG).splitlines():
        if ':' in line:
            key, val = line.split(':', 1)
            out[key.strip().lower()] = val.strip()
    return out


def display_mode():
    """当前 HDMI 输出模式，例：1920×1080p 60Hz（原文 `VIC: 16 1920x1080p60hz`）。"""
    raw = _hdmi().get('vic', '')
    m = re.search(r'(\d{3,4})x(\d{3,4})([pi])(\d+(?:\.\d+)?)hz', raw.lower())
    if not m:
        return ''
    hz = float(m.group(4))
    return '%s×%s%s %gHz' % (m.group(1), m.group(2), m.group(3), hz)


def link():
    """输出链路的位深与格式，驱动直报（例：12-bit · YUV422）。"""
    d = _hdmi()
    depth = d.get('colour depth', '')
    space = d.get('colourspace', '')
    bits = [x for x in (depth, space) if x]
    return ' · '.join(bits)


def link_available():
    return bool(_hdmi())


def colorimetry():
    """hdmitx 的色域字段。DV / RGB 输出时驱动把 Colourimetry 写成 default，
    这时退回「承载色彩 + 范围」（如 RGB - full range），仍是驱动直报的字段。"""
    d = _hdmi()
    space = d.get('colourimetry', '')
    if space and space.lower() != 'default':
        rng = d.get('ycc colour range', '')
        return space + (' - %s range' % rng if rng and rng != 'default' else '')
    carrier = d.get('colourspace', '')
    rng = d.get('colour range', '')
    if rng in ('', 'default'):
        rng = d.get('ycc colour range', '')
    if not carrier:
        return ''
    return carrier + (' - %s range' % rng if rng and rng != 'default' else '')


def color_range_fallback():
    """Kodi 没报输出色域时，用 hdmitx 的直报值兜底。"""
    return colorimetry()


def out_hdr_fallback():
    """Kodi 没报 videooutputhdrtype 时，用 hdmitx 的 EOTF 转述。

    驱动用行业缩写：DV-Std = 标准杜比视界（TV-led），DV-LL = 低延迟（Player-led）。"""
    eotf = _hdmi().get('eotf', '')
    low = eotf.lower()
    if low.startswith('dv'):
        return ('Dolby Vision (Player-led)' if 'll' in low
                else 'Dolby Vision (TV-led)')
    if eotf:
        return 'SDR' if low == 'sdr' else eotf
    return ''


def eotf_fallback():
    eotf = _hdmi().get('eotf', '').lower()
    if 'dolby' in eotf or eotf.startswith('dv'):
        return 'DV-STD (PQ)'
    return {'hdr10': 'PQ', 'hdr10+': 'PQ', 'hlg': 'HLG', 'sdr': 'SDR'}.get(eotf, '')


def tv_support():
    """电视（HDMI 接收端）的杜比视界能力 —— 转述驱动解析 EDID 后的结论。"""
    text = _read_text(CE_DV_CAP)
    if not text.strip():
        return ''
    low = text.lower()
    if "don't support" in low or 'not support' in low or 'no support' in low:
        return '不支持 Dolby Vision'
    m = re.search(r'VSVDB\s+Version:\s*V(\d+)', text, re.I)
    return ('支持（VSVDB V%s）' % m.group(1)) if m else '支持 Dolby Vision'


# ---------------------------------------------------------------- 型号 / 解码
def hdr10plus():
    """Amlogic 上没有 hades 的 HDR10+ 标记，片源类型只认 Kodi 的 video.hdr.type。"""
    return False


def chip():
    """SoC 型号：设备树 compatible（`amlogic,g12b` → `Amlogic g12b`）。"""
    soc = INFO.get('soc') or ''
    if soc:
        return _chip_marks(soc)
    compat = _clean(_read_text('/proc/device-tree/compatible'))
    if compat:
        parts = compat.replace(',', ' ').split()
        if parts:
            return _chip_marks(parts[0].title()
                              + (' ' + parts[1] if len(parts) > 1 else ''))
    return ''


def decode_line():
    """Amlogic 的硬解解码器名是 am-h265 / amc-*，不在 vaapi/dxva 那张表里，
    必须单独判 —— 否则《双子杀手》（am-h265）会被兜底判成「软解」。"""
    decoder = v('Player.Process(videodecoder)').lower()
    if not decoder:
        return DASH
    if (decoder.startswith('am-') or 'amcodec' in decoder
            or 'amlogic' in decoder or 'amvdec' in decoder):
        return '硬解'
    if any(k in decoder for k in ('v4l2', 'meson', 'aml')):
        return '硬解'
    return '软解'


def decoder_name():
    return v('Player.Process(videodecoder)').upper()


# ---------------------------------------------------------------- 音频
def _alsa_info():
    try:
        paths = sorted(glob.glob(ALSA_HW))
    except Exception:
        return {}
    for path in paths:
        try:
            with open(path) as handle:
                text = handle.read()
        except OSError:
            continue
        info = {}
        for line in text.splitlines():
            if ':' in line:
                key, value = line.split(':', 1)
                info[key.strip()] = value.strip()
        fmt = info.get('format', '')
        if 'IEC958' in fmt:
            continue
        channels = _int(info.get('channels', ''))
        if not channels:
            continue
        return {'channels': channels,
                'bits': ALSA_BITS.get(fmt),
                'rate': _int((info.get('rate') or '').split()[0])}
    return {}


def audio_depth():
    """位深 / 采样率：Amlogic 上 Kodi 常常只给编码格式，真实位深从 ALSA
    hw_params 拿；拿不到才按编码格式的常见规格（TrueHD/DTS-HD MA = 24bit）。"""
    codec = v('VideoPlayer.AudioCodec')
    hw = _alsa_info()
    bits = (_valid_bits(v('Player.Process(audiobitspersample)'))
            or ('24' if codec in DEPTH24 else '16' if codec in DEPTH16 else '')
            or (str(hw['bits']) if hw.get('bits') else ''))
    rate = (v('Player.Process(audiosamplerate)').strip()
            or (str(hw['rate']) if hw.get('rate') else ''))
    if bits and rate:
        return '%s-bit · %s' % (bits, _rate_text(rate))
    if bits:
        return '%s-bit' % bits
    return _rate_text(rate) or DASH


def audio_output():
    """输出声道：直通（pt-*）时就是片源声道；解码输出时看 ALSA 实际声道数。"""
    decoder = v('Player.Process(audiodecoder)')
    codec = v('VideoPlayer.AudioCodec')
    source_ch = _int(v('VideoPlayer.AudioChannels'))
    if not (codec or source_ch):
        return ''
    if decoder.startswith('pt-'):
        return (v('Player.Process(audiochannels)')
                or CHANNELS_INPUT.get(source_ch, ''))
    hw = _alsa_info()
    return (CHANNELS_INPUT.get(hw.get('channels') or 0, '')
            or v('Player.Process(audiochannels)')
            or CHANNELS_INPUT.get(source_ch, ''))


# ---------------------------------------------------------------- 系统


# ---------------------------------------------------------------- 能力
def caps():
    """这台机器上「确实读不到」的项，交给页面做悬浮提示用。"""
    return {
        'gpu.util': False,          # mpgpu 计数恒 0，不作数
        'gpu.temp.hw': False,       # 只有 SoC 温度
        'dv.l2': False,
        'dv.l3': False,
        'dv.l4': False,
    }


def gpu_meta():
    """主页 GPU 卡的型号 / 频率（占用率由 collector 给，读不到就是 —）。"""
    name = ''
    for path in sorted(glob.glob(GPUINFO_GLOB)):
        text = _clean(_read_text(path))
        m = re.search(r'Mali-[A-Z]?\d+\s+\d+\s+cores', text)
        if m:
            name = m.group(0)
            break
    freq = _int(_clean(_read_text(MPGPU_FREQ)))
    return {'name': name, 'freq': freq}


# ==========================================================================
# 面板版面（CoreELEC 盒子的皮肤 PPI = VS10 面板，与 小主机 的 Hades 面板不是同一套）
#
# 行名、行数、取值口径逐条照抄 CoreELEC 盒子 上
# `skin.arctic.fuse.3.p3i/1080i/Includes_PPI_Classic.xml` 与
# `Includes_Labels.xml` 里的变量规则（2026-12-05 截图逐行核对）：
#
#   视频 8 / 系统 8 / Dolby Vision 8 / 处理中 7 / 音频 7 / 元数据 7 = 45 行
#
# 与 小主机 的差别（不是「同一张表换数据源」，是**另一张表**）：
#   · 视频块没有「实时帧率 / 视频解码 / 片源亮度」，改有「像素格式 / 视频位深 /
#     去隔行」，末行是去隔行；
#   · 系统块没有「GPU」，处理器行是「温度 | 各核占用」，另有「AML 帧率」行
#     （丢帧信息在这里，不在元数据块）；
#   · 处理中块是 VS10 面板口径：「VS10 | VP 模式」「VS10 状态」「EOTF & 色域」
#     「媒体源（片源 HDR + 单/双层）」；
#   · 元数据块是 HDR10/RPU 的 MDL、CLL/FALL、L1 的 FLL 与 PQ、L5 偏移，
#     **没有 L2/L3/L4/L6 行，也没有「近 10 秒」**。
#
# 取值全部走 Amlogic 的 Player.Process(amlogic.*) 与 Kodi 21.3 原生 dovi 标签；
# 这里不碰 hades.*、不碰 DRM / EDID / SMBIOS。
# ==========================================================================

_CD_M2 = 'cd/m\u00b2'


def _keys_video():
    return ['显示模式', '视频模式', '像素格式', '视频位深', '宽高比',
            '解码器', '编解码器', '去隔行']


def _keys_system():
    return ['内存使用', '处理器', 'AML 帧率', '播放器缓存',
            '视频队列', '视频队列数据', '音频队列', '音频队列数据']


def _keys_dolby():
    return ['元数据', '版本', '配置文件', '级别',
            '指导层', '基础层', '增强层', 'CMv2.9 > CMv4.0']


def _keys_processing():
    return ['VS10 | VP 模式', 'VS10 状态', '比特率', 'EOTF & 色域',
            '色彩空间', '媒体源', '播放时间']


def _keys_audio():
    return ['编解码器', '位深', '比特率', '输入', '输出', '音频语言', '字幕语言']


def _keys_meta():
    return ['HDR10 MDL', 'HDR10 MaxCLL/FALL', 'RPU MDL', 'RPU MaxCLL/FALL',
            'FLL 最小 / 最大 / 平均', 'PQ 最小 / 最大 / 平均', 'L5 活动偏移']


def plan():
    """arm 这台机器的栏目清单（与 x86 的 46 行版面无关）。"""
    return [
        ('视频', _keys_video()),
        ('系统', _keys_system()),
        ('Dolby Vision', _keys_dolby()),
        ('处理中', _keys_processing()),
        ('音频', _keys_audio()),
        ('元数据', _keys_meta()),
    ]


# ---------------------------------------------------------------- 视频块
def _pixel_format():
    """像素格式：amlogic.pixformat 原值按面板规则换写法，DV Tunnel 时补后缀。"""
    raw = v('Player.Process(amlogic.pixformat)').strip()
    if not raw:
        return ''
    low = raw.lower()
    m = re.search(r'(\d+)\s*-?\s*bit', low)
    depth = m.group(1) if m else ''
    if 'rgb' in low:
        text = '%s-bit, RGB' % depth if depth else raw
    elif 'yuv420' in low:
        text = '%s-bit (YUV 4:2:0)' % depth if depth else raw
    elif 'yuv422' in low:
        text = '%s-bit (YUV 4:2:2)' % depth if depth else raw
    elif 'yuv444' in low:
        text = '%s-bit (YUV 4:4:4)' % depth if depth else raw
    else:
        text = raw
    if v('Player.Process(amlogic.vs10.mode.raw)') == '1':
        text += ' -> (DV Tunnel)'
    return text


def _video_bit_depth():
    depth = v('Player.Process(video.bit.depth)').strip()
    if depth == '0':                 # 面板：0 表示没报，按 8 位显示
        depth = '8'
    return ('%s-bit' % depth) if depth else ''


def _decoder_line():
    """解码器：`AM-H265 (HW)`。HW/SW 用面板同款条件标签判，不看名字猜。"""
    name = decoder_name()
    if not name:
        return ''
    return '%s (%s)' % (name, 'HW' if cond('Player.Process(videohwdecoder)')
                        else 'SW')


def _video_mode():
    """`3840x2160p 23.976FPS` —— 面板用小写 x、FPS 前不留空格。"""
    width = v('Player.Process(video.width.raw)').replace(',', '').strip()
    height = v('Player.Process(video.height.raw)').replace(',', '').strip()
    if not (width and height):
        width = v('Player.Process(videowidth)').replace(',', '').strip()
        height = v('Player.Process(videoheight)').replace(',', '').strip()
    if not (width and height):
        return ''
    return '%sx%s%s %sFPS' % (width, height,
                              v('Player.Process(videoscantype)'),
                              v('Player.Process(VideoFPS)'))


def video_rows():
    return {
        '显示模式': _row('显示模式',
                    v('Player.Process(amlogic.displaymode)') or display_mode()),
        '视频模式': _row('视频模式', _video_mode()),
        '像素格式': _row('像素格式', _pixel_format()),
        '视频位深': _row('视频位深', _video_bit_depth()),
        '宽高比': _row('宽高比', '%s:1' % v('Player.Process(videodar)')
                   if v('Player.Process(videodar)') else DASH),
        '解码器': _row('解码器', _decoder_line()),
        '编解码器': _row('编解码器', v('VideoPlayer.VideoCodec').upper()),
        '去隔行': _row('去隔行', _cap(v('Player.Process(deintmethod)'))),
    }


# ---------------------------------------------------------------- 系统块
def _cpu_line():
    """处理器：`44°C | 56 | 30 | 16 | 17 | 14 | 14`（温度 | 各核占用）。"""
    temp = v('System.CPUTemperature').strip()
    alt = v('System.CpuAltUsage').strip()
    parts = [x for x in (temp, alt) if x]
    return ' | '.join(parts)


def _aml_fps():
    r"""AML 帧率：`024 - 024 - 000 -> 24 FPS`（原始四段 + 丢失帧数）。

    面板末尾那一位其实是 Kodi 的刷新指示符，实测在 `-` `|` `\` `/` 之间每帧跳，
    不是数据 —— 剥掉，否则上屏会变成 `\-> FPS` 这种残字。"""
    info = v('Player.Process(amlogic.video.fps.info)')
    # 末尾那一位是 Kodi 的「刷新转圈」符号（实测在 - | \ / 之间跳），不是数据
    info = re.sub(r'[\s\\|/\-]+$', '', info).strip()
    drop = v('Player.Process(amlogic.video.fps.drop)').strip()
    if not info:
        return DASH
    return '%s -> %s FPS' % (info, drop) if drop else '%s -> FPS' % info


def _queue_row(key, label):
    return _row(key, _pct(label), bar=_pct_bar(label))


def system_rows():
    rows = {
        '内存使用': _row('内存使用', v('system.memory(used.percent)'),
                    '- (%s | %s)' % (v('system.memory(used)'),
                                     v('system.memory(total)'))),
        '处理器': _row('处理器', _cpu_line()),
        'AML 帧率': _row('AML 帧率', _aml_fps()),
    }
    for key, label in (('播放器缓存', 'Player.CacheLevel'),
                       ('视频队列', 'Player.Process(video.queue.level)'),
                       ('视频队列数据', 'Player.Process(video.queue.data.level)'),
                       ('音频队列', 'Player.Process(audio.queue.level)'),
                       ('音频队列数据', 'Player.Process(audio.queue.data.level)')):
        rows[key] = _queue_row(key, label)
    return rows


def _system_ordered():
    pool = system_rows()
    return [pool[k] for k in _keys_system()]


def _system_idle():
    """没在播：内存 / 处理器 / 各核占用仍实时，其余显 —。"""
    pool = {
        '内存使用': _row('内存使用', v('system.memory(used.percent)'),
                    '- (%s | %s)' % (v('system.memory(used)'),
                                     v('system.memory(total)'))),
        '处理器': _row('处理器', _cpu_line()),
    }
    for key in _keys_system():
        if key not in pool:
            pool[key] = _row(key, DASH)
    return [pool[k] for k in _keys_system()]


# ---------------------------------------------------------------- DV 块
def _dvp(key):
    return v('Player.Process(video.dovi.%s)' % key)

def _mark_arm(flag):
    """CoreELEC 盒子 面板的 DV 布尔行是绿圈勾（palegreen）；小主机 的 Hades 面板才是琥珀。"""
    text, state = _mark(flag)
    return text, ('tickg' if state == 'tick' else state)


def _src_hdr_type():
    """片源 HDR 类型在 `video.source.hdr.type`，不在 video.dovi.* 下面。"""
    return v('Player.Process(video.source.hdr.type)')


def _dv_profile_ext():
    """兼容级别后缀：0 / 6 / 空 不加，1→.1、2→.2、3→.3、8→.8（同皮肤规则）。"""
    compat = _dvp('bl.signal.compatibility').strip()
    return {1: '.1', 2: '.2', 3: '.3', 8: '.8'}.get(_int(compat), '')


def _dv_profile_var():
    """`Profile 7` / `Profile 8.1` / `-> Dolby Vision Profile 8.1`。"""
    src = _src_hdr_type()
    profile = _dvp('profile').strip()
    ext = _dv_profile_ext()
    if 'HDR10' in src and '8' in profile:
        return '-> Dolby Vision Profile %s%s' % (profile, ext)
    if 'Dolby Vision' in src and '0' in profile:
        return 'Profile 4'
    if profile in ('5', '7', '8'):
        return 'Profile %s%s' % (profile, ext)
    return ''


def _dv_el_text():
    """增强层：MEL 琥珀 / FEL 绿（皮肤 DVELVar 就是这么上色的）。"""
    kind = _dvp('el.type').lower()
    if 'minimum' in kind:
        return 'MEL', 'mk'
    if 'full' in kind:
        return 'FEL', 'mkg'
    return '', ''


def _conv_text():
    """VS10 把片源转成别的输出时的提示（皮肤 VideoConvVar）。"""
    src = _src_hdr_type()
    mode = v('Player.Process(amlogic.vs10.mode)')
    codec = _dvp('codec.string')
    # 片源本身带 DV 编码串（dvh1.07.06）时面板不提示转换
    if codec and any(codec.find(x) >= 0 for x in ('8', '7', '5', '4')):
        if 'HDR10' in src or 'SDR' in src:
            return ''
    if 'HDR10' in src and 'Dolby Vision' in mode:
        return '-> Dolby Vision Profile 8.1'
    if 'HDR10' in src and 'SDR' in mode:
        return '-> SDR'
    if 'SDR' in src and 'HDR10' in mode:
        return '-> HDR10'
    if 'SDR' in src and 'Dolby Vision' in mode:
        return '-> Dolby Vision Profile 8.1'
    if 'Dolby Vision' in src and 'SDR' in mode:
        return '-> SDR'
    if 'Dolby Vision' in src and 'HDR10' in mode:
        return '-> HDR10'
    return ''


def _cmv4_mark():
    """CMv2.9 > CMv4.0：皮肤判 meta.version 是否以 V 开头（VCMv4.0）。"""
    meta = _dvp('meta.version')
    if not meta:
        return DASH, ''
    return ('\u2713', 'tick') if meta.startswith('V') else ('\u2717', 'cross')


def dolby_rows():
    meta = _dvp('meta.version')
    profile = _dvp('profile').strip()
    compat = _dvp('bl.signal.compatibility').strip()
    major = _dvp('version.major').strip()
    minor = _dvp('version.minor').strip()
    level = _dvp('level').strip()
    rpu, rpu_st = _mark_arm(_dvp('rpu.present'))
    bl, bl_st = _mark_arm(_dvp('bl.present'))
    el, el_st = _mark_arm(_dvp('el.present'))
    cmv4, cmv4_st = _cmv4_mark()
    if cmv4_st == 'tick':
        cmv4_st = 'tickg'

    version = (major + ('.%s' % minor if minor else '')) if major else ''
    prof = (profile + ('.%s' % compat if compat else '')) if profile else ''
    return {
        '元数据': _row('元数据', meta),
        '版本': _row('版本', version),
        '配置文件': _row('配置文件', prof),
        '级别': _row('级别', level if level not in ('', '0') else NA),
        '指导层': _row('指导层', rpu, state=rpu_st),
        '基础层': _row('基础层', bl, state=bl_st),
        '增强层': _row('增强层', el, state=el_st),
        'CMv2.9 > CMv4.0': _row('CMv2.9 > CMv4.0', cmv4, state=cmv4_st),
    }


# ---------------------------------------------------------------- 处理中块
def vs10_badges():
    """`VS10 | VP 模式` 一行的两个圆徽标：('tick'|'cross'|'', ...)。"""
    mode = v('Player.Process(amlogic.vs10.mode)')
    if 'Bypass' in mode:
        vs10 = 'cross'
    elif any(x in mode for x in ('Dolby Vision', 'HDR10', 'SDR')):
        vs10 = 'tick'
    else:
        vs10 = ''
    vp = v('Player.Process(video.vpmode)').strip()
    vp_mark = 'tick' if vp == '1' else ('cross' if vp == '0' else '')
    return vs10, vp_mark


def _vs10_state():
    """`Dolby Vision Profile 7` + 绿色 `FEL`（面板是一句，FEL 单独上色）。"""
    src = _src_hdr_type()
    if not src:
        return '', '', ''
    base = ' '.join(x for x in (src, _dv_profile_var()) if x)
    el, el_st = _dv_el_text()
    conv = _conv_text()
    return ' '.join(x for x in (base, conv) if x), el, el_st


def _bitrate():
    """`82.74 Mb/s - (Ø 81.06 Mb/s)`：实时 + 括号平均值。"""
    live = v('Player.Process(video.live.mibit.rate)').strip()
    avg = v('VideoPlayer.VideoMibitRate').strip()
    if live:
        text = '%s Mb/s' % live
        if avg:
            text += ' - (\u00d8 %s Mb/s)' % avg
        return text
    if avg:
        return '- (\u00d8 %s Mb/s)' % avg
    return ''


def _color_space_arm():
    """色彩空间（皮肤 ColorSpaceVar）：SDR 大画面 → BT.709；P5 → IPTPQc2/IPT；
    否则用片源报的 colour primaries。"""
    src = _src_hdr_type()
    height = _int(v('Player.Process(video.height.raw)'))
    if 'SDR' in src and height is not None and height > 479:
        return 'BT.709'
    if '5' in _dvp('profile'):
        return 'IPTPQc2/IPT'
    prim = v('Player.Process(video.hdr.colour.primaries)').strip()
    return prim or NA


def _media_source():
    src = _src_hdr_type()
    if not src:
        return ''
    dual = _dvp('dual.track').strip()
    return '%s - (%s)' % (src, dual) if dual else src


def _vs10_row(vs10, vp):
    """一行两个圆徽标；`v` 仍给一份文本兜底（老页面不认 badges 时也有内容）。"""
    marks = {'tick': '\u2713', 'cross': '\u2717', '': DASH}
    row = _row('VS10 | VP 模式', '%s | %s' % (marks.get(vs10, DASH),
                                             marks.get(vp, DASH)))
    row['badges'] = [vs10, vp]
    return row


def processing_rows():
    state, el, el_st = _vs10_state()
    vs10, vp = vs10_badges()
    return {
        'VS10 | VP 模式': _vs10_row(vs10, vp),
        'VS10 状态': _row('VS10 状态', state, detail=el, state=el_st),
        '比特率': _row('比特率', _bitrate()),
        'EOTF & 色域': _row('EOTF & 色域',
                        v('Player.Process(amlogic.eoft_gamut)')),
        '色彩空间': _row('色彩空间', _color_space_arm()),
        '媒体源': _row('媒体源', _media_source()),
        '播放时间': _row('播放时间', _play_time()),
    }


# ---------------------------------------------------------------- 音频块
def _audio_bitrate():
    """`2,350 Kb/s - (Ø 3,153 Kb/s)`：实时 + 括号平均。"""
    live = v('Player.Process(audio.live.kibit.rate)').strip()
    avg = v('VideoPlayer.AudioKibitRate').strip()
    if live:
        text = '%s Kb/s' % live
        if avg:
            text += ' - (\u00d8 %s Kb/s)' % avg
        return text
    if avg:
        return '- (\u00d8 %s Kb/s)' % avg
    return ''


def _audio_depth_arm():
    """`24-bit / 48 kHz`（面板用斜杠，不是 x86 的点号）。"""
    codec = v('VideoPlayer.AudioCodec')
    bits = (_valid_bits(v('Player.Process(audiobitspersample)'))
            or ('24' if codec in DEPTH24 else '16' if codec in DEPTH16 else ''))
    rate = v('Player.Process(audio.sample.rate)').strip()
    if not rate:
        rate = v('Player.Process(audiosamplerate)').strip()
    text = '%s-bit' % bits if bits else ''
    rate_text = _rate_text(rate)
    if text and rate_text:
        return '%s / %s' % (text, rate_text)
    return text or rate_text or ''


def _audio_output_arm():
    """输出：直通就是「直通」；否则列声卡实际声道；都没有就是「解码」。"""
    codec = v('VideoPlayer.AudioCodec')
    source_ch = _int(v('VideoPlayer.AudioChannels'))
    if not (codec or source_ch):
        return ''
    if cond('Player.Passthrough'):
        return '直通'
    sink = v('Player.Process(audiochannelssink)').strip()
    return sink or '解码'


def _subtitle_arm():
    """字幕：`CHI | 简体中文`（皮肤 SubtitleVar + SubtitleNameVar，无格式后缀）。"""
    lang = v('VideoPlayer.SubtitlesLanguage').strip()
    if not lang:
        lang = v('VideoPlayer.SubtitlesLangEx').strip()
    if not lang:
        return NA
    if not cond('VideoPlayer.HasSubtitles'):
        return NA
    if not cond('VideoPlayer.SubtitlesEnabled'):
        return '已禁用'
    name = v('VideoPlayer.SubtitlesName').strip()
    if name.startswith('VideoPlayer.') or name.upper() == lang.upper():
        name = ''
    return '%s | %s' % (lang.upper(), name) if name else lang.upper()


def audio_rows():
    codec = v('VideoPlayer.AudioCodec')
    name = ('%s %s %s' % (AUDIO_CODECS.get(codec, '') if codec else DASH,
                          CHANNELS.get(_int(v('VideoPlayer.AudioChannels')), ''),
                          _audio_spatial())).strip()
    return {
        '编解码器': _row('编解码器', name),
        '位深': _row('位深', _audio_depth_arm()),
        '比特率': _row('比特率', _audio_bitrate()),
        '输入': _row('输入', v('Player.Process(audiochannels)')
                  or CHANNELS_INPUT.get(_int(v('VideoPlayer.AudioChannels')), NA)),
        '输出': _row('输出', _audio_output_arm()),
        '音频语言': _row('音频语言',
                    (v('VideoPlayer.AudioLanguage').upper()
                     + (' | %s' % v('VideoPlayer.AudioLanguageEx')
                        if v('VideoPlayer.AudioLanguageEx') else ''))
                    if v('VideoPlayer.AudioLanguage') else NA),
        '字幕语言': _row('字幕语言', _subtitle_arm()),
    }


def _audio_spatial():
    codec = v('VideoPlayer.AudioCodec')
    if codec == 'dtshd_ma_x_imax':
        return '(IMAX)'
    if codec in ('eac3_ddp_atmos', 'truehd_atmos'):
        return '(Atmos)'
    return ''


# ---------------------------------------------------------------- 元数据块
def _triple(first, second, third, unit):
    """`a l b l c 单位`：三段都读不到才整行 —。"""
    parts = [x.strip() if x else '' for x in (first, second, third)]
    if not any(parts):
        return ''
    return '%s l %s l %s %s' % (parts[0] or DASH, parts[1] or DASH,
                                parts[2] or DASH, unit)


def _pair(first, second, unit):
    parts = [x.strip() if x else '' for x in (first, second)]
    if not any(parts):
        return ''
    return '%s l %s %s' % (parts[0] or DASH, parts[1] or DASH, unit)


def meta_rows():
    """元数据 7 行（CoreELEC 盒子 面板的「HDR10 / RPU / FLL / PQ / L5」口径）。"""
    left = _dvp('l5.left.offset')
    right = _dvp('l5.right.offset')
    top = _dvp('l5.top.offset')
    bottom = _dvp('l5.bottom.offset')
    l5 = ''
    if any(x.strip() for x in (left, right, top, bottom) if x):
        l5 = '%s l %s l %s l %s' % tuple((x.strip() or DASH) if x else DASH
                                        for x in (left, right, top, bottom))
        l5 += '  \u2194 \u2195'
    return {
        'HDR10 MDL': _row('HDR10 MDL', _pair(
            v('Player.Process(video.hdr.min.lum)'),
            v('Player.Process(video.hdr.max.lum)'), _CD_M2)),
        'HDR10 MaxCLL/FALL': _row('HDR10 MaxCLL/FALL', _pair(
            v('Player.Process(video.hdr.max.cll)'),
            v('Player.Process(video.hdr.max.fall)'), _CD_M2)),
        'RPU MDL': _row('RPU MDL', _pair(
            _dvp('source.min.nits'), _dvp('source.max.nits'), _CD_M2)),
        'RPU MaxCLL/FALL': _row('RPU MaxCLL/FALL', _pair(
            _dvp('l6.max.cll'), _dvp('l6.max.fall'), _CD_M2)),
        'FLL 最小 / 最大 / 平均': _row('FLL 最小 / 最大 / 平均', _triple(
            _dvp('l1.min.nits'), _dvp('l1.max.nits'),
            _dvp('l1.avg.nits'), _CD_M2)),
        'PQ 最小 / 最大 / 平均': _row('PQ 最小 / 最大 / 平均', _triple(
            _dvp('l1.min.pq'), _dvp('l1.max.pq'),
            _dvp('l1.avg.pq'), '12-bit')),
        'L5 活动偏移': _row('L5 活动偏移', l5),
    }


# ---------------------------------------------------------------- 版面派发
_POOLS = {
    '视频': video_rows,
    '系统': system_rows,
    'Dolby Vision': dolby_rows,
    '处理中': processing_rows,
    '音频': audio_rows,
    '元数据': meta_rows,
}


def build(title, keys, playing):
    """给 ppiinfo 的 _build() 用：按 arm 自己的行清单出行。"""
    if title == '系统':
        return _system_ordered() if playing else _system_idle()
    if not playing:
        return [_row(k, DASH) for k in keys]
    pool = _POOLS[title]()
    return [pool[k] for k in keys]
