# -*- coding: utf-8 -*-
"""x86 平台（LibreELEC-Hades / Windows）的 PPI 取数实现。

**本文件与 ARM 的实现（plat_arm.py）互不引用、互不共用**：这里的每个函数只读
x86 才有的数据源 —— Hades 定制 Kodi 的 `hades.*` 属性、DRM 原子状态、显示器
EDID（Linux / 注册表）、SMBIOS 与 Windows 注册表；Amlogic 的 amhdmitx / mpgpu
节点在这里一概不出现。

小主机（LibreELEC 13，Hades 1.2.3）实测：Kodi 22 RC2 把 `video.dovi.*` 砍到只剩
L1 + 基础字段，L2/L3/L4/L5/L6/丢帧全在 Kodi 本体写的 `hades.dv.*` / `hades.play.*`
里；面板关掉这些属性仍在实时更新。
"""
import glob
import os
import re

from ppi_common import (DASH, v, prop, _int, _read_text, _read_bytes,
                        _clean, _row, _detail, _mark, _rate_text, _valid_bits,
                        _counter, _last_10s, _chip_marks, ALSA_HW, ALSA_BITS,
                        CHANNELS_INPUT, DEPTH24, DEPTH16)

NAME = 'x86'

# x86 的 Kodi 用同一套时钟出画面，`System.FPS` 与片源帧率一致（59.52 / 59.940），
# 可以作为实时帧率用。
REPORTS_PLAYBACK_FPS = True

DRM_STATE = '/sys/kernel/debug/dri/0/state'
DRM_EDID = '/sys/class/drm/card*-HDMI-*/edid'
CPUINFO_PATH = '/proc/cpuinfo'
DMI_DIR = '/sys/class/dmi/id/'

INFO = {}
_EDID_CACHE = {}


def configure(info):
    global INFO
    INFO = info or {}


def _is_win():
    return (INFO.get('id') == 'windows')


def hd(key):
    """Hades 定制 Kodi 写的窗口属性（小主机 唯一完整的数据源）。"""
    return prop('hades.dv.%s' % key)


# ---------------------------------------------------------------- 显示 / 链路
def _win_display_mode():
    """Windows 的输出分辨率：Kodi 的 System.ScreenWidth 在窗口模式下给的是窗口
    客户区（带 DPI 缩放），不是屏幕模式；这里改问系统要主显示器的物理像素与刷新率。"""
    try:
        import ctypes
        user32 = ctypes.windll.user32
        width = int(user32.GetSystemMetrics(0))
        height = int(user32.GetSystemMetrics(1))
        hz = 0
        dc = user32.GetDC(0)
        if dc:
            hz = int(ctypes.windll.gdi32.GetDeviceCaps(dc, 116))   # VREFRESH
            user32.ReleaseDC(0, dc)
        if width and height:
            return '%d×%d%s' % (width, height, (' %dHz' % hz) if hz else '')
    except Exception:
        return ''
    return ''


def display_mode():
    """x86 LibreELEC 由 Kodi 自己切模式，走 pippinfo 的 ScreenWidth 兜底；
    Windows 必须问系统（窗口客户区不是屏幕模式）。"""
    return _win_display_mode() if _is_win() else ''


def _drm_available():
    return (not _is_win()) and os.path.exists(DRM_STATE)


def _drm_link():
    """非 DV 且 hades.out 未写入时，从 DRM 原子状态读 HDMI 承载格式/位深。"""
    try:
        with open(DRM_STATE) as f:
            lines = f.read().splitlines()
    except OSError:
        return ''
    blocks = []
    cur = None
    for line in lines:
        s = line.strip()
        if s.startswith('connector['):
            cur = {'hdmi': 'HDMI' in s, 'fmt': '', 'bpc': '', 'maxbpc': ''}
            blocks.append(cur)
            continue
        if s.startswith(('crtc[', 'plane[', 'encoder[', 'writeback[', 'property[')):
            cur = None
            continue
        if cur is None:
            continue
        if s.startswith('output_format='):
            cur['fmt'] = s.split('=', 1)[1].strip()
        elif s.startswith('output_bpc='):
            cur['bpc'] = s.split('=', 1)[1].strip()
        elif s.startswith('max_requested_bpc='):
            cur['maxbpc'] = s.split('=', 1)[1].strip()
    for b in blocks:
        if not b['hdmi']:
            continue
        if b['fmt'] and b['bpc'] not in ('', '0'):
            return '%sbit，%s' % (b['bpc'], b['fmt'])
        if b['fmt'] and b['maxbpc'] not in ('', '0'):
            return '最多 %sbit，由驱动选择' % b['maxbpc']
        if b['fmt']:
            return '%s，位深自动（DRM）' % b['fmt']
    return ''


def link():
    depth = prop('hades.out.depth')
    kind = prop('hades.out.depthkind')
    if kind == 'dv':
        return '杜比视界 12bit / RGB 8bit 承载'
    if kind == 'link':
        return '%sbit，%s' % (depth, prop('hades.out.linkformat'))
    if kind == 'fixed':
        return '%sbit (固定)' % depth
    if kind == 'reported':
        return '%sbit (驱动直报)' % depth
    if kind == 'upto':
        return '最多 %sbit，由驱动选择' % depth
    if v('Player.Process(videooutputhdrtype)') == 'dolbyvision':
        return '杜比视界 12bit / RGB 8bit 承载'
    return _drm_link() or DASH


def link_available():
    if _is_win():
        return False
    if _drm_available():
        return True
    return bool(prop('hades.out.depthkind'))


def colorimetry():
    """Hades 把当前输出的色域与范围写成一句话（`BT.2020, PQ, limited range`）。"""
    color = prop('hades.video.color')
    if not color:
        return ''
    for space in ('BT.2020', 'BT.709', 'BT.601'):
        if space in color:
            for rng in ('limited range', 'full range'):
                if rng in color:
                    return '%s - %s' % (space, rng)
    return color


def color_range_fallback():
    return colorimetry()


def out_hdr_fallback():
    return ''


def eotf_fallback():
    return ''


# ---------------------------------------------------------------- EDID / 电视
def _edid_dv_version(data):
    """在 EDID 的 CTA-861 扩展块里找 Dolby 的 VSVDB（OUI 00-D0-46）。

    命中就返回 VSVDB 版本号（V2 的字节是 0x4d，高 3 位即版本），没命中返回 0。
    只读结构化字段，不做任何推理。"""
    if not data or len(data) < 128:
        return 0
    for base in range(0, len(data) - 127, 128):
        block = data[base:base + 128]
        if base == 0 or block[0] != 0x02:
            continue
        end = block[2] if block[2] else 4
        pos = 4
        while pos < end and pos + 4 < 128:
            tag = block[pos] >> 5
            ln = block[pos] & 0x1F
            if tag == 7 and ln >= 5 and block[pos + 1] == 0x01:
                if block[pos + 2:pos + 5] == b'\x46\xd0\x00':
                    ver = (block[pos + 5] >> 5) & 0x07 if pos + 5 < 128 else 0
                    return ver or 1
            pos += 1 + ln
    return 0


def _linux_edid():
    if 'linux' in _EDID_CACHE:
        return _EDID_CACHE['linux']
    data = b''
    try:
        paths = sorted(glob.glob(DRM_EDID))
    except Exception:
        paths = []
    for path in paths:
        raw = _read_bytes(path)
        if len(raw) >= 128 and raw[:8] == b'\x00\xff\xff\xff\xff\xff\xff\x00':
            data = raw
            break
    _EDID_CACHE['linux'] = data
    return data


def _win_edid():
    """Windows 把显示器 EDID 存在注册表 Enum\\DISPLAY 下，逐个实例找第一份合法 EDID。"""
    if 'win' in _EDID_CACHE:
        return _EDID_CACHE['win']
    data = b''
    try:
        import winreg
        root = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                              r"SYSTEM\CurrentControlSet\Enum\DISPLAY")
        for i in range(winreg.QueryInfoKey(root)[0]):
            try:
                mon = winreg.OpenKey(root, winreg.EnumKey(root, i))
            except OSError:
                continue
            for j in range(winreg.QueryInfoKey(mon)[0]):
                try:
                    inst = winreg.OpenKey(mon, winreg.EnumKey(mon, j))
                    dp = winreg.OpenKey(inst, r"Device Parameters")
                    raw = bytes(winreg.QueryValueEx(dp, "EDID")[0])
                except Exception:
                    continue
                if len(raw) >= 128 and raw[:8] == b'\x00\xff\xff\xff\xff\xff\xff\x00':
                    data = raw
                    break
            if data:
                break
    except Exception:
        data = b''
    _EDID_CACHE['win'] = data
    return data


def tv_support():
    """电视的杜比视界能力：Linux x86 直读 HDMI 口 EDID，Windows 读注册表 EDID。
    命中 Dolby VSVDB 才算支持，读不到返回空（面板显 —）。"""
    data = _win_edid() if _is_win() else _linux_edid()
    ver = _edid_dv_version(data)
    if ver:
        return '支持（VSVDB V%d）' % ver
    if len(data) >= 128:
        return '不支持 Dolby Vision'
    return ''


# ---------------------------------------------------------------- 型号 / 解码
def _win_cpu_name():
    """Windows 的 CPU 型号在注册表 HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0。"""
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE,
                             "HARDWARE\\DESCRIPTION\\System\\CentralProcessor\\0")
        raw = str(winreg.QueryValueEx(key, "ProcessorNameString")[0] or '')
    except Exception:
        return ''
    return re.sub(r'\s+', ' ', _clean(raw))


def hdr10plus():
    """Hades 在 video.hdr.type 之外另给一个 HDR10+ 判定。"""
    return prop('hades.video.hdr10plus') == 'yes'


def chip():
    """CPU / SoC 型号。cpuinfo 常写成「AMD Ryzen 9 7940HS w/ Radeon 780M
    Graphics」—— 型号到 "w/" 为止，后半句是核显。"""
    soc = INFO.get('soc') or ''
    if soc:
        return _chip_marks(soc)
    if _is_win():
        return _chip_marks(_win_cpu_name().split(' w/ ')[0])
    for line in _read_text(CPUINFO_PATH).splitlines():
        if line.lower().startswith('model name'):
            return _chip_marks(line.split(':', 1)[1].split(' w/ ')[0])
    return ''


def decode_line():
    """x86 的硬解 API 名单（vaapi / dxva / d3d11 …），不含 Amlogic 前缀。"""
    api = prop('hades.video.api')
    kind = prop('hades.video.decoding')
    decoder = v('Player.Process(videodecoder)')
    if not api:
        for cand in ('vaapi', 'vdpau', 'cuda', 'dxva', 'd3d11', 'videotoolbox'):
            if cand in decoder.lower():
                api = cand.upper()
                break
    if kind in ('hw', 'sw'):
        return ('硬解' if kind == 'hw' else '软解') + (' - %s' % api if api else '')
    if any(k in decoder.lower() for k in ('vaapi', 'vdpau', 'cuda', 'd3d', 'dxva')):
        return '硬解' + (' - %s' % api if api else '')
    if decoder:
        return '软解' + (' - %s' % api if api else '')
    return DASH


def decoder_name():
    decoder = v('Player.Process(videodecoder)')
    line = decode_line()
    if ' - ' in line:
        api = line.split(' - ')[-1]
        if api and decoder.upper().endswith('-' + api.upper()):
            decoder = decoder[:-(len(api) + 1)]
    return decoder.upper()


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
    codec = v('VideoPlayer.AudioCodec')
    hw = _alsa_info()
    bits = (_valid_bits(prop('hades.audio.srcbits'))
            or ('24' if codec in DEPTH24 else '16' if codec in DEPTH16 else '')
            or _valid_bits(v('Player.Process(audiobitspersample)'))
            or (str(hw['bits']) if hw.get('bits') else ''))
    rate = (prop('hades.audio.srcrate')
            or v('Player.Process(audiosamplerate)').strip()
            or (str(hw['rate']) if hw.get('rate') else ''))
    if bits and rate:
        return '%s-bit · %s' % (bits, _rate_text(rate))
    if bits:
        return '%s-bit' % bits
    return _rate_text(rate) or DASH


def audio_output():
    decoder = v('Player.Process(audiodecoder)')
    codec = v('VideoPlayer.AudioCodec')
    source_ch = _int(v('VideoPlayer.AudioChannels'))
    if not (codec or source_ch):
        return ''
    if (decoder.startswith('pt-') or prop('hades.audio.path') == 'bitstream'):
        return (v('Player.Process(audiochannels)')
                or CHANNELS_INPUT.get(source_ch, ''))
    hw = _alsa_info()
    out_ch = hw.get('channels') or _int(prop('hades.audio.channels'))
    return (prop('hades.audio.spk')
            or CHANNELS_INPUT.get(out_ch, '')
            or v('Player.Process(audiochannels)')
            or CHANNELS_INPUT.get(source_ch, ''))


# ---------------------------------------------------------------- 系统
def system_rows():
    cpu = (prop('PPIClassic.CpuPercent') or prop('PPI.CpuUsage')
           or prop('hades.sys.cpu')).rstrip('%').strip()
    gpu = (prop('PPIClassic.GpuPercent') or prop('PPI.GpuUsage')
           or prop('hades.sys.gpu')).rstrip('%').strip()
    temp = v('System.CPUTemperature') or prop('hades.sys.gputemp')
    return {
        '处理器': _row('处理器', ('%s%%' % cpu) if cpu else DASH,
                    _detail(v('System.CPUTemperature'), prop('PPIClassic.CpuModel'))),
        'GPU': _row('GPU', ('%s%%' % gpu) if gpu else DASH,
                    _detail(prop('PPIClassic.GpuTemp') or prop('hades.sys.gputemp'),
                            prop('PPIClassic.GpuModel'))),
    }


# ---------------------------------------------------------------- Dolby Vision
def _dv(key):
    return v('Player.Process(video.dovi.%s)' % key)


def dolby_rows():
    meta = _dv('meta.version')
    cm = prop('hades.dv.cm')            # '2.9' / '4.0'
    cmsent = prop('hades.dv.cmsent')    # 'v40added' = 运行时补成 CMv4.0
    profile = _dv('profile')
    major = _dv('version.major')
    minor = _dv('version.minor')
    compat = _dv('bl.signal.compatibility')
    level = _dv('level')
    rpu, rpu_st = _mark(_dv('rpu.present'))
    bl, bl_st = _mark(_dv('bl.present'))
    el, el_st = _mark(_dv('el.present'))

    if cm == '2.9':
        cm_text = 'CMv2.9'
    elif cm in ('4.0', '4'):
        cm_text = 'CMv4.0'
    else:
        cm_text = meta or DASH

    if cmsent == 'v40added':
        cmv4, cmv4_st = '\u2713', 'tick'
    elif cm or meta:
        cmv4, cmv4_st = '\u2717', 'cross'
    else:
        cmv4, cmv4_st = DASH, ''
    return {
        'CMv版本': _row('CMv版本', cm_text),
        '版本': _row('版本', (major + ('.%s' % minor if minor else ''))
                  if major not in ('', '0') else DASH),
        '配置文件': _row('配置文件', (profile + ('.%s' % compat if compat else ''))
                    if profile not in ('', '0') else DASH),
        '级别': _row('级别', level if level not in ('', '0') else DASH),
        '指导层 (RPU)': _row('指导层 (RPU)', rpu, state=rpu_st),
        '基础层 (BL)': _row('基础层 (BL)', bl, state=bl_st),
        '增强层 (EL)': _row('增强层 (EL)', el, state=el_st),
        'CMv2.9 > CMv4.0': _row('CMv2.9 > CMv4.0', cmv4, state=cmv4_st),
    }


def source_lum():
    src = prop('hades.dv.source')
    if src:
        return '%s nits' % src
    lo = _dv('source.min.nits')
    hi = _dv('source.max.nits')
    if lo and hi:
        return '%s / %s nits' % (lo, hi)
    return DASH


def dvmeta_rows():
    """元数据 8 行：hades.dv.* 优先（小主机 全套有值），回退 Kodi 原生 video.dovi.*。

    L3 / L4 只在 hades 证明 RPU 真的解出来了（l1 有值）而片源没带该块时，补
    `0 / 0 / 0`、`0 / 0` —— 这是原面板的行为；没有 hades 就证明不了，仍显 —。"""
    has_dv = bool(hd('l1'))

    l1 = hd('l1')
    if l1:
        l1_text = '%s nits' % l1
    else:
        parts = [_dv('l1.%s.nits' % k) for k in ('min', 'avg', 'max')]
        l1_text = ('%s / %s / %s nits' % tuple(parts)) if any(parts) else DASH

    l2, l2t = hd('l2'), hd('l2targets')
    l2_text = ('%s: %s nits' % (l2, l2t)) if (l2 and l2t) else DASH

    l3_text = hd('l3') or ('0 / 0 / 0' if has_dv else DASH)
    l4_text = hd('l4') or ('0 / 0' if has_dv else DASH)

    l5 = hd('l5')
    if not l5:
        left = _dv('l5.left.offset')
        right = _dv('l5.right.offset')
        top = _dv('l5.top.offset')
        bottom = _dv('l5.bottom.offset')
        l5 = ('%s / %s / %s / %s' % (left, right, top, bottom)
              if (left or right or top or bottom) else DASH)

    l6 = hd('l6')
    nums = re.findall(r'\d+(?:\.\d+)?', l6 or '')
    if l6 and l6 != 'none' and len(nums) >= 2:
        l6_text = '%s / %s nits' % (nums[1], nums[0])
    else:
        cll, fall = _dv('l6.max.cll'), _dv('l6.max.fall')
        l6_text = ('%s / %s nits' % (fall, cll)) if (fall or cll) else DASH

    # 面板口径：这一行永远给两个数字（hades 在丢帧为 0 时写空串，不能因此显 —）
    dropped = _counter(prop('hades.play.dropped'),
                       v('Player.Process(videodroppedframes)'))
    skipped = _counter(prop('hades.play.skipped'),
                       v('Player.Process(videoskippedframes)'))

    shown = hd('shown')
    shown_text = ('%s 帧 · %s 失帧' % (shown, hd('notshown') or '0')
                  if shown else _last_10s())

    return {
        'L1 最小 / 均 / 最大': _row('L1 最小 / 均 / 最大', l1_text),
        'L2 微调': _row('L2 微调', l2_text),
        'L3 最小 / 均 / 最大': _row('L3 最小 / 均 / 最大', l3_text),
        'L4 锚点 / 功率': _row('L4 锚点 / 功率', l4_text),
        'L5 偏移': _row('L5 偏移', l5),
        'L6 均值 / 峰值': _row('L6 均值 / 峰值', l6_text),
        '丢帧 / 跳帧': _row('丢帧 / 跳帧', '%s / %s' % (dropped, skipped)),
        '近 10 秒': _row('近 10 秒', shown_text),
    }


# ---------------------------------------------------------------- 能力
def caps():
    return {}


def gpu_meta():
    """x86 的 GPU 型号/频率由 collector（DRM / NVML / LHM）给，这里不重复取。"""
    return {}
