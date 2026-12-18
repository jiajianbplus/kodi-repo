# -*- coding: utf-8 -*-
"""PPI 公共底座：与平台无关的读取原语、码表、行构造与文本格式化。

这里**不放任何平台分支**。凡是「Amlogic 读哪个节点、x86 读哪个节点」这类
差异，一律写在 plat_arm.py / plat_x86.py 里，两边互不 import、互不共用。

本模块只给 ppiinfo（版面）与两个平台模块提供零件：
  · 标签读取：v() / prop() / cond()  —— 认不出的标签名、Kodi 的「忙」等
    状态词都按空处理，绝不当成数据；
  · 码表：音频/声道/分辨率/像素格式/字幕格式；
  · 行构造：_row() / _detail() / _mark()；
  · 文本：文件名、播放时间、帧率窗口、音频采样率归一。
"""
import re
import time

from urllib.parse import parse_qsl, unquote

import xbmc
import xbmcgui

ADDON_ID = "service.elecmonitor"
NA = "不适用"
DASH = "—"

# 这五条是「占满度」指标，前端会在百分比后面画数据条 + 数值
QUEUE_KEYS = ("播放器缓存", "视频队列", "视频队列数据", "音频队列", "音频队列数据")

# ---------------------------------------------------------------- 码表
AUDIO_CODECS = {
    'aac': 'AAC', 'aac_latm': 'AAC', 'aac_lc': 'AAC', 'he_aac': 'AAC',
    'he_aac_v2': 'AAC', 'aac_ssr': 'AAC', 'aac_ltp': 'AAC',
    'ac3': 'Dolby Digital', 'aif': 'AIFF', 'aifc': 'AIFF', 'aiff': 'AIFF',
    'alac': 'ALAC', 'ape': 'APE', 'cdda': 'CDDA', 'dca': 'DTS', 'dts': 'DTS',
    'dolbydigital': 'Dolby Digital', 'dtshd': 'DTS-HD', 'dtshd_ma': 'DTS-HD MA',
    'dtshd_hra': 'DTS-HD HRA', 'dtshd_ma_x': 'DTS:X MA',
    'dtshd_ma_x_imax': 'DTS:X', 'eac3': 'Dolby Digital Plus',
    'eac3_ddp_atmos': 'Dolby Digital Plus', 'flac': 'FLAC', 'mp1': 'MP1',
    'mp2': 'MP2', 'mp3': 'MP3', 'mp3float': 'MP3', 'ogg': 'OGG', 'opus': 'OPUS',
    'pcm': 'PCM', 'pcm_bluray': 'PCM', 'pcm_s16le': 'PCM', 'pcm_s24le': 'PCM',
    'truehd': 'Dolby TrueHD', 'truehd_atmos': 'Dolby TrueHD', 'vorbis': 'Vorbis',
    'wav': 'WAV', 'wavpack': 'WAVP', 'wmapro': 'WMA-PRO', 'wmav2': 'WMA',
}

CHANNELS = {1: '1.0', 2: '2.0', 4: '4.0', 5: '5.0', 6: '5.1', 7: '6.1',
            8: '7.1', 10: '9.1'}

CHANNELS_INPUT = {
    1: 'Mono', 2: 'FL, FR', 3: 'FL, FR, LFE', 4: 'FL, FR, BL, BR',
    5: 'FL, FR, LFE, BL, BR', 6: 'FL, FR, FC, LFE, SL, SR',
    7: 'FL, FR, FC, LFE, BC, SL, SR', 8: 'FL, FR, FC, LFE, BL, BR, SL, SR',
    9: 'FL, FR, FC, LFE, BL, BR, SL, SR, FWL',
    10: 'FL, FR, FC, LFE, BL, BR, SL, SR, FWL, FWR',
}

VID_RES = {'8K': '7680×4320', '4K': '3840×2160', '1080': '1920×1080',
           '720': '1280×720', '576': '1024×576', '540': '960×540',
           '480': '854×480'}

PIX_FORMATS = {'yuv420p': 'YUV420', 'yuv420p10le': 'YUV420 10bit',
               'yuv422p': 'YUV422', 'yuv422p10le': 'YUV422 10bit',
               'nv12': 'NV12', 'p010': 'P010', 'p016': 'P016'}

VIDEO_CODEC_NAMES = {'hevc': 'H.265', 'avc': 'H.264', 'h264': 'H.264',
                     'av1': 'AV1', 'vp9': 'VP9', 'mpeg2video': 'MPEG-2',
                     'mpeg2': 'MPEG-2'}

SUB_CODECS = {'ff-pgssub': 'PGS', 'ff-srt': 'SRT', 'subrip': 'SRT',
              'ff-ass': 'ASS', 'ff-ssa': 'ASS', 'ff-mov_text': 'TXT',
              'ff-dvdsub': 'VobSub'}

DEPTH24 = ('dtshd_ma', 'dtshd_hr', 'dtshd_hra', 'dtshd', 'dtshd_ma_x',
           'dtshd_ma_x_imax', 'truehd', 'truehd_atmos', 'mlp')
DEPTH16 = ('ac3', 'eac3', 'eac3_ddp_atmos', 'dts', 'dca', 'mp2')

# 两块盒子都用 ALSA 的 hw_params（x86 与 Amlogic 的路径一致，属于内核通用接口）
ALSA_HW = '/proc/asound/card*/pcm*p/sub0/hw_params'
ALSA_BITS = {'S16_LE': 16, 'S16_BE': 16, 'S24_LE': 24, 'S24_3LE': 24,
             'S32_LE': 32, 'S32_BE': 32, 'FLOAT_LE': 32, 'FLOAT_BE': 32}


# ---------------------------------------------------------------- 标签读取
def _raw_label(label):
    """原样读一个信息标签，不做任何清洗（平台能力探测要用原始返回）。"""
    try:
        return xbmc.getInfoLabel(label) or ""
    except Exception:
        return ""


# Kodi 对「有这个名字但当前取不到」的标签会给一个本地化状态词（实测中文界面
# 是「忙」「不可用」），那也不是数据，和标签名回显一样按空处理。
SENTINEL_VALUES = ('忙', '不可用', '不适用', '未知', 'busy', 'not available',
                   'n/a', 'na', 'unknown')


def v(label):
    """读一个 Kodi 信息标签；异常一律当空串，绝不让采集线程挂掉。

    Kodi 遇到不认识的信息标签（老版本 / 平台没实现）会把**标签名本身**当结果
    返回，例如 CoreELEC 盒子 上的 Player.Process(videooutputhdrtype)。那不是数据，按空处理。
    """
    out = _raw_label(label)
    if out.strip() == label or out.strip().lower() == label.lower():
        return ""
    if out.strip().lower() in SENTINEL_VALUES:
        return ""
    return out


def cond(expr):
    try:
        return bool(xbmc.getCondVisibility(expr))
    except Exception:
        return False


def prop(key):
    """Home 窗口属性（hades.* / PPIClassic.* 都从这里读）。"""
    try:
        return xbmcgui.Window(10000).getProperty(key) or ""
    except Exception:
        return ""


def _int(raw):
    s = (raw or "").strip().replace(",", "")
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _cap(s):
    return s[:1].upper() + s[1:] if s else s


def _pct(label):
    raw = v(label)
    n = _int(raw)
    if n is not None and n < 0:
        return "0%"
    return "%s%%" % raw if raw else DASH


def _pct_bar(label):
    """把同一条百分比读数再给一份 0~100 的整数，给前端画数据条用。"""
    n = _int(v(label))
    if n is None:
        return None
    return max(0, min(100, n))


def _strip(path):
    """去掉 [COLOR xxx]...[/COLOR]，同时告诉调用方里面有没有高亮色。"""
    text = path or ""
    hl = bool(re.search(r'\[COLOR\s+palegreen\]', text, re.I))
    text = re.sub(r'\[/?COLOR[^\]]*\]', '', text)
    return text.strip(), hl


def _read_text(path, limit=0):
    """读文本节点；无权 / 不存在 / 二进制 一律返回空串。"""
    try:
        with open(path, 'r', errors='replace') as handle:
            return handle.read(limit) if limit else handle.read()
    except (OSError, IOError):
        return ''


def _read_bytes(path):
    try:
        with open(path, 'rb') as handle:
            return handle.read(4096)
    except (OSError, IOError):
        return b''


def _clean(s):
    return (s or '').replace('\x00', '').replace('\u00a0', ' ').strip()


# ---------------------------------------------------------------- 文本归一
def _rate_text(raw):
    """采样率统一成 kHz。三个来源的单位不一样：Kodi 标签是 Hz（48,000），
    Hades 属性是 kHz（48），个别构建给 MHz（0.048）—— 按数量级判定。"""
    text = (raw or '').split()[0].replace(',', '') if (raw or '').split() else ''
    try:
        value = float(text)
    except ValueError:
        return ''
    if value <= 0:
        return ''
    if value >= 1000:
        khz = value / 1000.0
    elif value >= 1:
        khz = value
    else:
        khz = value * 1000.0
    return '%d kHz' % khz if khz == int(khz) else '%g kHz' % khz


def _valid_bits(raw):
    text = (raw or '').strip()
    return text if text in ('16', '20', '24', '32') else ''


def _play_time():
    duration = v('Player.Duration')
    if not duration or cond('PVR.IsPlayingTV'):
        return NA
    # Player.Progress 在 Kodi 22 给的是裸数字（"14"），原面板写成 "(14%)"
    pct = v('Player.Progress').strip().rstrip('%')
    head = '%s / %s' % (v('Player.Time'), duration)
    return ('%s (%s%%)' % (head, pct)) if pct else head


# 认得出这些扩展名，才算「拿到了文件名」；否则（plugin.video.juku 这种）继续找。
MEDIA_EXT = ('.mkv', '.mp4', '.m4v', '.mov', '.avi', '.wmv', '.flv', '.webm',
             '.ts', '.m2ts', '.mts', '.mpg', '.mpeg', '.rmvb', '.rm', '.iso',
             '.m3u8', '.mpd', '.mp3', '.flac', '.m4a', '.aac', '.wav', '.ogg',
             '.ape', '.mka', '.dts', '.strm')

# 播放器 / 插件给的占位名，不是真文件名（Emby 直连流实测是 unknown.mkv）
PLACEHOLDER_STEMS = ('unknown', 'video', 'index', 'stream', 'playlist')


def _last_segment(raw):
    """取路径最后一段：去掉查询串 / 锚点 / 反斜杠目录，URL 编码还原。"""
    s = (raw or '').strip()
    if not s:
        return ''
    try:
        s = unquote(s)
    except Exception:
        pass
    s = s.replace('\\', '/').split('?')[0].split('#')[0].rstrip('/')
    return s.rsplit('/', 1)[-1].strip()


def _looks_file(name):
    if not name or not name.lower().endswith(MEDIA_EXT):
        return False
    stem = name.rsplit('.', 1)[0].strip().lower()
    return not (stem in PLACEHOLDER_STEMS or stem.startswith('unknown'))


def _from_plugin(raw):
    """从播放地址的查询参数里找真实文件名（巨库用 file_name，直链用 url）。"""
    if not raw or '?' not in raw:
        return ''
    try:
        pairs = parse_qsl(raw.split('?', 1)[1], keep_blank_values=False)
    except Exception:
        return ''
    got = {}
    for key, val in pairs:
        got.setdefault((key or '').lower(), val)
    for key in ('file_name', 'filename', 'name', 'file', 'vod_title', 'title',
                'url', 'path', 'play_url', 'src', 'link'):
        seg = _last_segment(got.get(key))
        if _looks_file(seg):
            return seg
    return ''


def _playing_file():
    """Kodi 自己的「正在播什么」，比信息标签更贴近播放器实际状态。"""
    try:
        return xbmc.Player().getPlayingFile() or ''
    except Exception:
        return ''


def _filename():
    """当前**实际在播**的文件名：不是插件 id，不是完整路径，也不带 URL 签名。"""
    raws = [v('Player.Filename'), v('Player.FilenameAndPath'),
            v('Player.FileNameAndPath'), v('VideoPlayer.FileNameAndPath'),
            _playing_file()]
    raws = [r.strip() for r in raws if (r or '').strip()]
    # 1) 正常情况：末段本身就是媒体文件名
    for raw in raws:
        seg = _last_segment(raw)
        if _looks_file(seg):
            return seg
    # 2) 末段是插件 id / 签名路径：翻查询参数里的真实文件名
    for raw in raws:
        seg = _from_plugin(raw)
        if seg:
            return seg
    # 3) 兜底：标题自带扩展名时（部分插件把文件名直接当标题）
    for raw in (v('Player.Title'), v('VideoPlayer.Title')):
        seg = _last_segment(raw)
        if _looks_file(seg):
            return seg
    return ''


def _subtitle():
    lang = v('VideoPlayer.SubtitlesLanguage')
    if not lang:
        return NA
    if not cond('VideoPlayer.SubtitlesEnabled'):
        return '已禁用'
    base = lang.upper()
    name = v('VideoPlayer.SubtitlesName')
    if name.startswith('VideoPlayer.') or name.upper() == base:
        name = ''
    tag = SUB_CODECS.get(v('Player.Process(subtitledecoder)'), '')
    # 原面板写法是「CHI - PGS」：语言大写 + 空格连字符空格 + 字幕格式
    return base + (' - %s' % tag if tag else '') + (' - %s' % name if name else '')


# ---------------------------------------------------------------- 行构造
def _detail(temp, model):
    # 盒子上 PPIClassic.GpuTemp 偶尔是空括号 / 不换行空格，直接拼会变成「- () Mali-G52」
    def clean(s):
        s = (s or '').replace('\u00a0', ' ').strip()
        return s.strip('()（）').strip()

    temp, model = clean(temp), clean(model)
    if temp in ('-', '—'):
        temp = ''
    if model in ('-', '—'):
        model = ''
    if temp and model:
        return '- (%s) %s' % (temp, model)
    if temp:
        return '- (%s)' % temp
    if model:
        return '- %s' % model
    return ''


def _mark(flag):
    """布尔行：1 → 勾，0 → 叉，读不到 → —。前端按 st 画成圆形徽标。"""
    if flag == '1':
        return '\u2713', 'tick'
    if flag == '0':
        return '\u2717', 'cross'
    return DASH, ''


def _row(k, value, detail="", state="", bar=None):
    text, hl = _strip(value)
    return {"k": k, "v": text or DASH, "d": detail or "",
            "hl": hl, "st": state, "bar": bar}


def _chip_marks(text):
    """去掉型号里的 (R) / (TM) 商标标记、压掉多余空格 —— 只动这些符号。"""
    out = (text or '')
    for mark in ('(R)', '(r)', '(TM)', '(tm)', '(C)', '(c)'):
        out = out.replace(mark, '')
    return re.sub(r'\s+', ' ', out).strip()


def _counter(*candidates):
    """计数器取值：第一个「纯数字」的来源胜出，全没有就给 '0'。
    面板这一行从不用 —（原面板 data.py 是 `or '0'`），所以兜底 0 而不是空。"""
    for raw in candidates:
        text = (raw or '').strip()
        if text.isdigit():
            return text
    return '0'


# ---------------------------------------------------------------- 帧率窗口
# 近 10 秒：按「采样到的实时帧率 × 时长」累加，失帧 = 窗口内掉到峰值 5 帧/秒
# 以下的采样数（正常播放恒为 0）。
_FPS_WIN = []
_FPS_WIN_SECONDS = 10.0
_FPS_SAMPLE_STEP = 0.5


def _fps_gui(vfps):
    """System.FPS 是 GUI 重绘率，不等于播放帧率。

    小主机（x86）在播时它与片源一致（59.52 / 59.940）；CoreELEC 盒子（CoreELEC，Amlogic）
    把视频交给独立视频层，GUI 几乎不重绘，只有 0.5~4，照显就是「1.13 FPS /
    23.976 FPS」这种假数。判据只看数：低于片源帧率一半，就当这台机器没报
    播放帧率，显 —（而不是把 GUI 重绘率当播放帧率）。"""
    raw = v('System.FPS')
    value = None
    try:
        value = float((raw or '').strip())
    except ValueError:
        value = None
    if value is None or value <= 0:
        return DASH, False
    src = None
    try:
        src = float((vfps or '').strip())
    except ValueError:
        src = None
    if src and value < src * 0.5:
        return DASH, False
    return ('%.2f' % value), True


def _fps_line(gfps, vfps):
    """「23.41 FPS / 23.976 FPS」。机子没报播放帧率时给「— / 23.976 FPS」，
    别把 FPS 单位挂在一个破折号后面。"""
    if gfps == DASH:
        return '%s / %s FPS' % (DASH, vfps) if vfps else DASH
    return '%s FPS / %s FPS' % (gfps, vfps) if vfps else '%s FPS' % gfps


def _note_fps(fps, vfps):
    """每 0.5s 记一次实时帧率；与 _fps_gui() 同一判据，不合格的采样不进窗口。

    判的是**传进来的这次采样**（snapshot 传 System.FPS，回归可直接喂值），
    不回头再读标签 —— 否则离线夹具里 System.FPS 与采样值会打架。"""
    try:
        value = float(str(fps).strip()) if fps is not None else 0.0
    except (TypeError, ValueError):
        return
    if value <= 0:
        return
    try:
        src = float((vfps or '').strip())
    except (TypeError, ValueError):
        src = None
    if src and value < src * 0.5:
        return
    now = time.time()
    _FPS_WIN.append((now, value))
    while _FPS_WIN and now - _FPS_WIN[0][0] > _FPS_WIN_SECONDS + 1.0:
        _FPS_WIN.pop(0)


def _last_10s():
    """近 10 秒累加帧数 + 失帧数（掉到窗口峰值 5 帧/秒以下的采样）。"""
    if not _FPS_WIN:
        return DASH
    now = time.time()
    span = _FPS_WIN_SECONDS
    samples = [(t, f) for (t, f) in _FPS_WIN if now - t <= span]
    if len(samples) < 2:
        return DASH
    peak = max(f for (_t, f) in samples)
    frames = sum(f * _FPS_SAMPLE_STEP for (_t, f) in samples)
    spikes = sum(1 for (_t, f) in samples if f < peak - 5.0)
    return '%d 帧 · %d 失帧' % (int(round(frames)), spikes)
