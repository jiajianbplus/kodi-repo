# -*- coding: utf-8 -*-
"""PPI 播放信息采集（在 Kodi 进程内运行）—— 版面层 + 平台派发。

内容与取数口径对齐盒子上的 script.ppi.classic（PPI 面板）：同一批栏目、同样的
中文行名、同样的顺序与格式。这里只做三件事：

  1. **排版**：六块（视频 8 / 系统 8 / Dolby Vision 8 / 处理中 7 / 音频 7 /
     元数据 8），行清单与行内容分开写；
  2. **通用取数**：Kodi 标签本身与平台无关的部分（编码格式、宽高比、码率、
     音频编码、播放时间、文件名……）；
  3. **平台派发**：安装时探测出的身份证（platform_profile）决定调用哪套实现 ——
     `plat_arm.py`（Amlogic / CoreELEC）或 `plat_x86.py`（LibreELEC-Hades /
     Windows）。**两套实现互不引用、互不共用**，这里只按统一接口调用。

本模块只在 Kodi 解释器里可用（import xbmc）。由 service.py 每 0.5s 采一次并
POST 给 collector，页面侧从 /api/ppi 读取。
"""
import re

import platform_profile
import ppi_common as C
import plat_arm
import plat_x86

from ppi_common import (DASH, NA, v, cond, _int, _cap, _pct, _pct_bar,
                        _row, _play_time, _filename, _subtitle, _note_fps,
                        _fps_gui, _fps_line, _raw_label,
                        QUEUE_KEYS, AUDIO_CODECS, CHANNELS, CHANNELS_INPUT,
                        VIDEO_CODEC_NAMES, PIX_FORMATS, VID_RES)

# 平台身份证：安装/首次启动时写进 addon 的 userdata，之后每次查看 PPI 都用它派发
PLAT = platform_profile.load()

_PLAT_MODULES = {'arm': plat_arm, 'x86': plat_x86}


def use_platform(family, info=None):
    """按 family 换用一套平台实现（服务启动时用一次；离线回归也走它）。"""
    global P, PLAT
    module = _PLAT_MODULES.get(family)
    if module is None:
        raise ValueError('unknown platform family: %r' % (family,))
    if info is not None:
        PLAT = info
    P = module
    module.configure(PLAT)
    return P


P = use_platform(PLAT.get('family', 'x86'))

# 平台探测函数（回归与诊断直接用）
detect_platform = platform_profile.detect_platform


# ---------------------------------------------------------------- 能力探测
# 可选标签不是每套 Kodi 都有：不认识的标签 Kodi 会把标签名原样返回。
# 进 Kodi 后探一次并缓存，用来决定「这一栏要不要出这一行」。
_OPT_LABELS = (
    ('dv.meta', 'Player.Process(video.dovi.meta.version)'),
    ('dv.codec', 'Player.Process(video.dovi.codec.string)'),
    ('dv.dual', 'Player.Process(video.dovi.dual.track)'),
    ('dv.l1', 'Player.Process(video.dovi.l1.max.nits)'),
    ('dv.l5', 'Player.Process(video.dovi.l5.top.offset)'),
    ('dv.l6', 'Player.Process(video.dovi.l6.max.cll)'),
    ('dv.eltype', 'Player.Process(video.dovi.el.type)'),
    ('br.video', 'Player.Process(videolivebitrate)'),
    ('out.hdr', 'Player.Process(videooutputhdrtype)'),
)

_CAPS = {}
_CAPS_ECHO = None


def caps():
    """当前 Kodi 认识哪些可选标签。用一条不存在的标签判断「不认识是否回显」：
    回显 → 逐条探测；不回显 → 无法区分，按全支持处理。"""
    global _CAPS_ECHO
    if _CAPS:
        return _CAPS
    probe = _raw_label('Player.Process(video.dovi.__probe__)')
    _CAPS_ECHO = probe.strip() == 'Player.Process(video.dovi.__probe__)'
    for key, label in _OPT_LABELS:
        if _CAPS_ECHO:
            _CAPS[key] = _raw_label(label).strip() != label
        else:
            _CAPS[key] = True
    return _CAPS


# ---------------------------------------------------------------- 通用取数
def _src_hdr():
    hdr = v('Player.Process(video.hdr.type)')
    if 'Dolby Vision' in hdr:
        return 'Dolby Vision'
    if 'HDR10Plus' in hdr:
        return 'HDR10+'
    if 'HDR10' in hdr and hdr != 'HDR10':
        return 'HDR10+'
    if P.hdr10plus():
        return 'HDR10+'
    if 'Vivid' in hdr:
        return 'HDR Vivid'
    if hdr == 'HDR10':
        return 'HDR10'
    if 'HLG' in hdr:
        return 'HLG'
    if 'SDR' in hdr:
        return 'SDR'
    if hdr:
        return _cap(hdr)
    return DASH


def _out_hdr():
    out = v('Player.Process(videooutputhdrtype)')
    src = v('Player.Process(video.hdr.type)')
    cfg = v('Player.Process(video.dovi.has.config)')
    if out == 'dolbyvision' and cfg == '0':
        if 'HDR10' in src and src != 'HDR10':
            return '[COLOR palegreen]HDR10+ > Dolby Vision Profile 8.1[/COLOR]'
        if src == 'HDR10':
            return '[COLOR palegreen]HDR10 > Dolby Vision Profile 8.1[/COLOR]'
        if 'Vivid' in src:
            return '[COLOR palegreen]HDR Vivid > Dolby Vision Profile 8.1[/COLOR]'
        if 'HLG' in src:
            return '[COLOR palegreen]HLG > Dolby Vision Profile 8.4[/COLOR]'
        if 'SDR' in src:
            return '[COLOR palegreen]SDR > Dolby Vision Profile 8.2[/COLOR]'
    if out == 'dolbyvision':
        return 'Dolby Vision (TV-led)'
    if out == 'sdr' and 'Dolby Vision' in src:
        return '[COLOR palegreen]Dolby Vision > SDR[/COLOR]'
    if out == 'hdr10' and 'Dolby Vision' in src:
        return '[COLOR palegreen]Dolby Vision > HDR10[/COLOR]'
    if out == 'hlg' and 'Dolby Vision' in src:
        return '[COLOR palegreen]Dolby Vision > HLG[/COLOR]'
    if out == 'hdr10plus':
        return 'HDR10+'
    if out == 'hdr10':
        return 'HDR10'
    if out == 'hlg':
        return 'HLG'
    if out == 'sdr':
        return 'SDR'
    if out:
        return _cap(out)
    # Kodi 没报输出类型时交给平台：CoreELEC 用 hdmitx 的 EOTF，x86 没有这一路
    return P.out_hdr_fallback() or DASH


def _dv_profile():
    profile = v('Player.Process(video.dovi.profile)')
    if profile == '5':
        return 'Profile 5'
    if profile == '7':
        return 'Profile 7'
    if profile == '8':
        compat = _int(v('Player.Process(video.dovi.bl.signal.compatibility)'))
        return 'Profile 8' + {1: '.1', 2: '.2', 3: '.3', 4: '.4',
                              8: '.8'}.get(compat, '.1')
    return ''


def _dv_el():
    el = v('Player.Process(video.dovi.el.type)')
    if 'minimum' in el:
        return ' MEL'
    if 'full' in el:
        return ' FEL'
    return ''


def _eotf():
    out = v('Player.Process(videooutputhdrtype)')
    mapped = {'dolbyvision': 'DV-STD (PQ)', 'hdr10plus': 'PQ', 'hdr10': 'PQ',
              'hlg': 'HLG', 'sdr': 'SDR'}.get(out, '')
    if mapped:
        return mapped
    return P.eotf_fallback() or DASH


def _color_space():
    if v('Player.Process(video.dovi.profile)') == '5':
        return 'IPTPQc2/IPT'
    hdr = v('Player.Process(video.source.hdr.type)')
    if hdr == 'SDR':
        return 'BT.709'
    if not hdr:
        return DASH          # 读不到不等于「不适用」
    return 'BT.2020'


def _color_range():
    # 平台直报优先（x86: hades.video.color；ARM: hdmitx 的 colourimetry）
    real = P.color_range_fallback()
    if real:
        return real
    out = v('Player.Process(videooutputhdrtype)')
    if out in ('dolbyvision', 'hdr10', 'hdr10plus', 'hlg'):
        return 'BT.2020 - limited range'
    if out == 'sdr':
        return 'BT.709 - limited range'
    return _color_space()


def _video_size():
    """片源实际宽×高；逗号是千位分隔，显示时去掉。"""
    width = v('Player.Process(videowidth)').replace(',', '').strip()
    height = v('Player.Process(videoheight)').replace(',', '').strip()
    if width and height:
        return '%s×%s' % (width, height)
    return VID_RES.get(v('VideoPlayer.VideoResolution'), '%sx%s' % (width, height))


def _video_codec_name():
    codec = v('VideoPlayer.VideoCodec') or v('Player.Process(videocodec)')
    if codec:
        return VIDEO_CODEC_NAMES.get(codec, codec.upper())
    # 硬解下 pixformat 给的是解码器 id（Windows 实测 d3d11va_vld），不是编码格式
    pix = v('Player.Process(pixformat)')
    if pix and not re.search(r'd3d11|vaapi|dxva|vdpau|mediacodec|_vld$', pix, re.I):
        return PIX_FORMATS.get(pix, pix)
    return DASH


# ---------------------------------------------------------------- 音频（通用）
def _audio_codec():
    codec = v('VideoPlayer.AudioCodec')
    # 读不到就是读不到（起播瞬间 Kodi 会短暂给空），显 —；「不适用」留给真没有音轨
    return AUDIO_CODECS.get(codec, '') if codec else DASH


def _audio_channels():
    return CHANNELS.get(_int(v('VideoPlayer.AudioChannels')), '')


def _audio_spatial():
    codec = v('VideoPlayer.AudioCodec')
    if codec == 'dtshd_ma_x_imax':
        return '(IMAX)'
    if codec in ('eac3_ddp_atmos', 'truehd_atmos'):
        return '(Atmos)'
    return ''


def _bitrate():
    live = v('Player.Process(audiolivebitrate)')
    m = re.search(r'[\d,]+', live or '')
    kbps = int(m.group(0).replace(',', '')) if m else 0
    if not kbps:
        kbps = _int(v('VideoPlayer.AudioBitRate')) or 0
    return '%d kb/s' % kbps if kbps else DASH


def _audio_input():
    channels = _int(v('VideoPlayer.AudioChannels'))
    return (v('Player.Process(audiochannels)')
            or CHANNELS_INPUT.get(channels, NA))


def _audio_language():
    lang = v('VideoPlayer.AudioLanguage')
    lang_ex = v('VideoPlayer.AudioLanguageEx')
    if lang:
        return lang.upper() + (' | %s' % lang_ex if lang_ex else '')
    return NA


# --------------------------------------------------------------------------
# 每栏的「行清单」与「行内容」分开写：
#   _keys_*()  —— 这一栏该出哪些行（在播与空闲共用）
#   _pool_*()  —— 每行的实际内容（键名必须与 _keys_* 完全一致）
# --------------------------------------------------------------------------
def _keys_video():
    # 行名与顺序照抄原面板的「视频」块：最后一行是片源亮度
    return ['显示模式', '视频模式', '实时帧率', '宽高比', '视频编码', '解码器',
            '视频解码', '片源亮度']


def _pool_video():
    scan = v('Player.Process(videoscantype)')
    vfps = v('Player.Process(videofps)')
    mode = P.display_mode()
    # 只有报播放帧率的平台才把 System.FPS 当实时帧率（ARM 只是 GUI 重绘率）
    gfps, gui_ok = _fps_gui(vfps) if P.REPORTS_PLAYBACK_FPS else (DASH, False)
    return {
        '显示模式': _row('显示模式', mode or '%s×%s%s %sHz' % (
            v('System.ScreenWidth'), v('System.ScreenHeight'), scan, vfps)),
        # 优先用解码器报的实际宽高（1920×1072 这种非标准高度不能套 1080 档）
        '视频模式': _row('视频模式', '%s%s %sFPS' % (_video_size(), scan, vfps)),
        '实时帧率': _row('实时帧率', _fps_line(gfps, vfps),
                    detail="" if gui_ok else "GUI 重绘率，本机未报播放帧率"),
        '宽高比': _row('宽高比', '%s:1' % v('Player.Process(videodar)')),
        '视频编码': _row('视频编码', _video_codec_name()),
        '解码器': _row('解码器', P.decoder_name()),
        '视频解码': _row('视频解码', P.decode_line()),
        '片源亮度': _row('片源亮度', P.source_lum()),
    }


def _keys_processing():
    return ['片源 HDR', '输出 HDR', '输出曲线', '实时码率', '色彩空间',
            '输出链路', '播放时间']


def _pool_processing():
    src_hdr = _src_hdr()
    dv_profile = _dv_profile()
    el = _dv_el().strip()
    base = ('%s %s' % (src_hdr, dv_profile)).strip()
    return {
        # 原面板把「MEL / FEL」单独标成琥珀色：放进说明位（.d），由状态 mk 上色
        '片源 HDR': _row('片源 HDR', base, detail=el,
                      state='mk' if el else
                      ('hl' if dv_profile in ('Profile 5', 'Profile 8.1') else '')),
        '输出 HDR': _row('输出 HDR', _out_hdr()),
        '输出曲线': _row('输出曲线', _eotf()),
        '实时码率': _row('实时码率', v('Player.Process(videolivebitrate)')),
        '色彩空间': _row('色彩空间', _color_range()),
        '输出链路': _row('输出链路', P.link()),
        '播放时间': _row('播放时间', _play_time()),
    }


def _keys_system():
    return ['内存使用', '处理器', 'GPU'] + list(QUEUE_KEYS)


def _pool_system():
    """内存/队列两类照抄标签；处理器与 GPU 交平台（温度口径与读法各不同）。"""
    rows = {
        '内存使用': _row('内存使用', v('system.memory(used.percent)'),
                    '- (%s | %s)' % (v('system.memory(used)'),
                                     v('system.memory(total)'))),
    }
    rows.update(P.system_rows())
    for key, label in (('播放器缓存', 'Player.CacheLevel'),
                       ('视频队列', 'Player.Process(videoqueuelevel)'),
                       ('视频队列数据', 'Player.Process(videoqueuedatalevel)'),
                       ('音频队列', 'Player.Process(audioqueuelevel)'),
                       ('音频队列数据', 'Player.Process(audioqueuedatalevel)')):
        rows[key] = _row(key, _pct(label), bar=_pct_bar(label))
    return rows


def _pool_system_ordered():
    pool = _pool_system()
    return [pool[k] for k in _keys_system()]


def _idle_system_rows():
    """没在播时：内存/处理器/GPU 仍实时，五条队列显 —。"""
    rows = {
        '内存使用': _row("内存使用", v('system.memory(used.percent)'),
                    '- (%s | %s)' % (v('system.memory(used)'),
                                     v('system.memory(total)'))),
    }
    rows.update(P.system_rows())
    for key in QUEUE_KEYS:
        rows[key] = _row(key, DASH)
    return [rows[k] for k in _keys_system()]


def _keys_audio():
    return ['音频编码', '位深', '比特率', '输入', '输出', '音频语言', '字幕语言']


def _pool_audio():
    codec = _audio_codec()
    name = ('%s %s %s' % (codec, _audio_channels(), _audio_spatial())).strip() \
        if codec != DASH else DASH
    return {
        '音频编码': _row('音频编码', name),
        '位深': _row('位深', P.audio_depth()),
        '比特率': _row('比特率', _bitrate()),
        '输入': _row('输入', _audio_input()),
        '输出': _row('输出', P.audio_output()),
        '音频语言': _row('音频语言', _audio_language()),
        '字幕语言': _row('字幕语言', _subtitle()),
    }


def _keys_dolby():
    return ['CMv版本', '版本', '配置文件', '级别',
            '指导层 (RPU)', '基础层 (BL)', '增强层 (EL)', 'CMv2.9 > CMv4.0']


def _pool_dolby():
    return P.dolby_rows()


def _keys_dvmeta():
    return ['L1 最小 / 均 / 最大', 'L2 微调', 'L3 最小 / 均 / 最大', 'L4 锚点 / 功率',
            'L5 偏移', 'L6 均值 / 峰值', '丢帧 / 跳帧', '近 10 秒']


def _pool_dvmeta():
    return P.dvmeta_rows()


def _plan():
    """整块面板的栏目清单（在播与空闲共用）。

    **行清单本身也是平台相关的**：CoreELEC 盒子（Amlogic / CoreELEC）的皮肤是 VS10 面板，
    栏目与行名跟 小主机（Hades）不是同一张表 —— 所以平台模块可以自带 plan()，
    这里只是 x86 的默认版面（视频 8 / 系统 8 / Dolby Vision 8 / 处理中 7 /
    音频 7 / 元数据 8）。下发顺序必须是 视频 / 系统 / Dolby Vision / 处理中 /
    音频 / 元数据 —— 前端按 grid 逐行铺，顺序错会配错列。"""
    own = getattr(P, 'plan', None)
    if own is not None:
        return own()
    return [
        ('视频', _keys_video()),
        ('系统', _keys_system()),
        ('Dolby Vision', _keys_dolby()),
        ('处理中', _keys_processing()),
        ('音频', _keys_audio()),
        ('元数据', _keys_dvmeta()),
    ]


_POOLS = {
    '视频': _pool_video,
    '处理中': _pool_processing,
    '系统': _pool_system,
    '音频': _pool_audio,
    'Dolby Vision': _pool_dolby,
    '元数据': _pool_dvmeta,
}


def _build(title, keys, playing):
    """按平台出行：平台模块有自己的 build() 就用它（CoreELEC 盒子的 VS10 面板），
    否则走这里的 x86 默认版面。"""
    own = getattr(P, 'build', None)
    if own is not None:
        return own(title, keys, playing)
    if title == '系统':
        return _pool_system_ordered() if playing else _idle_system_rows()
    if not playing:
        return [_row(k, DASH) for k in keys]
    pool = _POOLS[title]()
    return [pool[k] for k in keys if k in pool]


# ---------------------------------------------------------------- 环境
def _kodi_short():
    raw = v('System.BuildVersion')
    short = raw.split('(')[0].split('Git:')[0].strip()
    return short or DASH


def _plat_payload():
    c = dict((k, bool(val)) for k, val in caps().items())
    try:
        c.update(P.caps())
    except Exception:
        pass
    return {
        "id": PLAT.get('id'),
        "family": PLAT.get('family'),
        "label": PLAT.get('label'),
        "full": PLAT.get('full') or PLAT.get('label'),
        "device": PLAT.get('device'),
        "device_src": PLAT.get('device_src'),
        "arch": PLAT.get('arch'),
        "kernel": PLAT.get('kernel'),
        "kodi": _kodi_short(),
        # 这两项原来占版面两行（电视支持 / 芯片），现在挪到右上角平台标识的
        # 悬浮提示里，信息不丢
        "chip": P.chip(),
        "tv": P.tv_support(),
        "echo": bool(_CAPS_ECHO),
        "caps": c,
    }


def _idle_snapshot():
    """没在播时的整帧：骨架 + 系统栏实时三项，只读必要的标签。"""
    secs = []
    for title, keys in _plan():
        secs.append({"t": title, "rows": _build(title, keys, False)})
    return {"playing": False, "title": "", "file": "", "dv": False,
            "plat": _plat_payload(), "secs": secs}


def snapshot():
    """采一次，返回 {playing, title, file, plat, secs:[{t, rows:[...]}]}。"""
    # 播放状态只能看条件，不能看 VideoCodec：停止播放后那个标签仍留着上一部的值
    playing = (cond('Player.HasVideo') or cond('Player.HasAudio')
               or cond('Player.HasMedia') or cond('Player.Playing'))
    if not playing:
        C._FPS_WIN[:] = []
        return _idle_snapshot()

    # 每 0.5s 记一次实时帧率，供「近 10 秒」累加；不报播放帧率的平台不进窗口
    if P.REPORTS_PLAYBACK_FPS:
        _note_fps(v('System.FPS'), v('Player.Process(videofps)'))
    else:
        C._FPS_WIN[:] = []

    secs = []
    for title, keys in _plan():
        secs.append({"t": title, "rows": _build(title, keys, True)})

    dv_visible = bool(v('Player.Process(video.dovi.has.config)') == '1'
                      or v('Player.Process(video.dovi.meta.version)')
                      or v('Player.Process(video.dovi.codec.string)'))
    return {
        "playing": True,
        "title": v('Player.Title') or v('VideoPlayer.Title'),
        "file": _filename(),
        "dv": dv_visible,
        "plat": _plat_payload(),
        "secs": secs,
    }
