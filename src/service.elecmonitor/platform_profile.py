# -*- coding: utf-8 -*-
"""平台身份证：**安装/首次启动时探测一次**，落地成 platform.json。

PPI 的取数实现分成两套、互不共用：
  · plat_arm.py —— Amlogic / CoreELEC（aarch64）
  · plat_x86.py —— x86_64 的 LibreELEC（小主机，Hades 构建）与 Windows

本模块只回答一个问题：「这台机器属于哪套实现」。答案是安装时算出来的，
存进 addon 的 userdata 目录（`addon_data/service.elecmonitor/platform.json`），
之后每次查看 PPI 都按它派发，不再逐项现场猜。
"""
import json
import os
import re
import socket
import subprocess
import sys

try:
    import xbmc
    import xbmcaddon
except ImportError:            # 离线回归
    xbmc = None
    xbmcaddon = None

ADDON_ID = 'service.elecmonitor'
PROFILE_NAME = 'platform.json'
PROFILE_VERSION = 3

OS_RELEASE_PATH = '/etc/os-release'
DMI_DIR = '/sys/class/dmi/id/'
DT_DIR = '/proc/device-tree/'

MACRO_ARM = ('aarch64', 'armv7', 'armv8', 'armv6', 'arm64', 'arm')


# ---------------------------------------------------------------- 小工具
def _read_text(path):
    try:
        with open(path, 'r', errors='replace') as handle:
            return handle.read()
    except (OSError, IOError):
        return ''


def _clean(s):
    return (s or '').replace('\x00', '').replace('\u00a0', ' ').strip()


def _os_release():
    out = {}
    for line in _read_text(OS_RELEASE_PATH).splitlines():
        if '=' in line:
            key, val = line.split('=', 1)
            out[key.strip()] = val.strip().strip('"')
    return out


def _machine():
    try:
        return (os.uname().machine or '').lower()
    except Exception:
        return ''


def _windows_version():
    """返回 (紧凑名, 完整名, NT 版本)。ProductName 在 Win11 上仍写 Windows 10，
    按 build 号 >= 22000 纠正。"""
    name, disp, build = 'Windows', '', ''
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion")
        try:
            name = str(winreg.QueryValueEx(key, "ProductName")[0] or name)
        except OSError:
            pass
        try:
            disp = str(winreg.QueryValueEx(key, "DisplayVersion")[0] or '')
        except OSError:
            pass
        try:
            build = str(winreg.QueryValueEx(key, "CurrentBuildNumber")[0] or '')
        except OSError:
            pass
    except Exception:
        pass
    if build.isdigit() and int(build) >= 22000 and 'Windows 10' in name:
        name = name.replace('Windows 10', 'Windows 11')
    full = (name + ' ' + disp).strip() if disp else name
    short = 'Windows 11' if 'Windows 11' in name else name.split(' ')[0]
    label = (short + ' ' + disp).strip() if disp else short
    return label, full, ('NT 10.0.%s' % build if build else '')


def _host():
    try:
        return _clean(xbmc.getInfoLabel('System.FriendlyName') or '') if xbmc else ''
    except Exception:
        return ''


# ---------------------------------------------------------------- 设备型号
# 展示名有明确的「主来源 / 兜底来源」两级，不许混着猜：
#   主来源（硬件型号，按平台顺序取第一个可用值）
#     Windows                 Win32_ComputerSystem.Model → Win32_BaseBoard.Product
#     Linux / ARM 盒子         /proc/device-tree/model → DMI product_name → board_name
#   兜底来源（系统主机名）
#     socket.gethostname() —— 内核 hostname，也是 Kodi「友好名称」的默认值
#   最后才是「未知设备」。任一来源取到占位串/空串都按「不可用」处理，继续往下走。
_BAD_MODEL = frozenset((
    '', 'none', 'n/a', 'na', 'null', 'unknown', 'undefined', 'not specified',
    'not available', 'default string', 'system product name',
    'system manufacturer', 'system version', 'to be filled by o.e.m.',
    'to be filled by oem', 'o.e.m.', 'oem', 'all series', 'invalid',
    'type1productconfigid', 'base board product name', 'chassis manufacture',
    '未识别', '未知', '未知设备', '-', '--', '—',
))

# 设备树 model 只写厂商的机型（CoreELEC 常见），单靠它认不出是哪台盒子，
# 按「探测失败」处理，交给兜底来源。只做整串匹配，不拿子串误杀真型号。
_DT_VENDOR_ONLY = frozenset((
    'beelink', 'ugoos', 'amlogic', 'hardkernel', 'odroid', 'khadas', 'minix',
    'wetek', 'vero', 'xiaomi', 'google', 'rockchip', 'allwinner', 'banana pi',
    'libre computer', 'radxa', 'orange pi', 'orangepi', 'pine64',
    'raspberry pi', 'raspberry pi foundation', 'nvidia', 'broadcom',
))

_BAD_HOST = frozenset(('localhost', 'localhost.localdomain', '(none)', 'none', ''))

# 型号是「装好就不变」的静态信息；缓存键带上路径，离线回归换夹具时不会串味
_MODEL_CACHE = {}


def _model_text(raw):
    """型号原文规范化：去 NUL/控制符、合并空白、剥掉包裹的引号。"""
    text = (raw or '').replace('\x00', '')
    text = re.sub(r'[\x01-\x1f\x7f]', ' ', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return text.strip('"\'').strip()


def _usable_model(raw, vendor=''):
    """过滤空值/占位串/纯符号/与厂商重名，返回可用型号，否则空串。"""
    text = _model_text(raw)
    if not (2 <= len(text) <= 64):
        return ''
    low = text.lower()
    if low in _BAD_MODEL:
        return ''
    if vendor and low == _model_text(vendor).lower():
        return ''
    if not re.search(r'[0-9a-z]', low):      # 纯标点/纯中文标点之类
        return ''
    return text


def _dt_model():
    """设备树 model；只写厂商名的机型视为不可用。"""
    text = _usable_model(_read_text(DT_DIR + 'model'))
    if text and text.lower() not in _DT_VENDOR_ONLY:
        return text
    return ''


def _dmi_model():
    """DMI 产品名 → 主板名。整串等于 sys_vendor 的当厂商名丢弃。"""
    vendor = _clean(_read_text(DMI_DIR + 'sys_vendor'))
    for name in ('product_name', 'board_name'):
        text = _usable_model(_read_text(DMI_DIR + name), vendor)
        if text:
            return text
    return ''


def _wmi(script):
    """跑一条 PowerShell 并解析 JSON；失败一律返回 {}，不抛给调用方。"""
    try:
        kwargs = {}
        if os.name == 'nt':
            kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
        out = subprocess.check_output(
            ['powershell', '-NoProfile', '-NonInteractive', '-Command', script],
            stderr=subprocess.DEVNULL, timeout=6, **kwargs)
    except Exception:                      # noqa: BLE001 —— 没有 powershell 也要能跑
        return {}
    try:
        data = json.loads(out.decode('utf-8', 'replace') or '{}')
    except ValueError:
        return {}
    if isinstance(data, list):
        data = data[0] if data else {}
    return data if isinstance(data, dict) else {}


def _win_model():
    """Windows：整机 Model 优先，其次主板 Product。"""
    data = _wmi('Get-CimInstance Win32_ComputerSystem | '
                'Select-Object Manufacturer,Model | ConvertTo-Json -Compress')
    text = _usable_model(data.get('Model'), data.get('Manufacturer'))
    if text:
        return text, 'wmi'
    data = _wmi('Get-CimInstance Win32_BaseBoard | '
                'Select-Object Manufacturer,Product | ConvertTo-Json -Compress')
    text = _usable_model(data.get('Product'), data.get('Manufacturer'))
    if text:
        return text, 'baseboard'
    return '', ''


def hardware_model(nt=None):
    """真实硬件型号，返回 (型号, 来源)。来源 ∈ dt|dmi|wmi|baseboard|''。"""
    nt = (os.name == 'nt' or sys.platform.startswith('win')) if nt is None else nt
    key = (bool(nt), DT_DIR, DMI_DIR)
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]
    if nt:
        model, src = _win_model()
    else:
        model, src = _dt_model(), 'dt'
        if not model:
            model, src = _dmi_model(), 'dmi'
        if not model:
            src = ''
    _MODEL_CACHE[key] = (model, src)
    return _MODEL_CACHE[key]


def sys_host():
    """系统主机名（内核 hostname）；无效值返回空串。"""
    try:
        text = (socket.gethostname() or '').strip()
    except Exception:                      # noqa: BLE001
        text = ''
    return text if text.lower() not in _BAD_HOST else ''


# ---------------------------------------------------------------- 用户改名
# 展示名允许用户在页面上覆盖，三种方式：
#   auto   —— 默认：硬件型号优先、主机名兜底（探测链见上）
#   host   —— 固定显示系统名（内核 hostname）
#   custom —— 用户自己起的名字（最多 24 字，中文也算）
# 落在运行时数据目录的 device_alias.json（4.8 起与其它数据一起在 Kodi 的
# userdata/addon_data/service.elecmonitor/：zip 升级只换插件目录、数据目录从不被
# 碰 —— 老注释「不在 addon_data」的方向反了，正是要搬进去才不丢），
# 格式 {"mode": "...", "custom": "..."}。读的时候带 mtime 缓存，1Hz 轮询不重复解析。
ALIAS_NAME = 'device_alias.json'
ALIAS_MODES = ('auto', 'host', 'custom')
ALIAS_MAX = 24
_ALIAS_CACHE = {'stamp': None, 'value': ('auto', '')}


def alias_path():
    env = (os.environ.get('ELEC_DEVICE_ALIAS') or '').strip()
    if env:
        return env
    import data_dir
    return data_dir.get(ALIAS_NAME)


def _usable_alias(raw):
    """自定义名判据：1~24 字，至少含一个字母/数字/汉字，且不是占位串。

    注意不能用 _usable_model：它要求含 [0-9a-z]，会把「客厅主机」这种纯中文名误杀。
    """
    text = _model_text(raw)
    if not (1 <= len(text) <= ALIAS_MAX):
        return ''
    if not re.search(r'[0-9a-z\u4e00-\u9fff]', text.lower()):
        return ''
    if text.lower() in _BAD_MODEL:
        return ''
    return text


def device_alias():
    """读用户选择，返回 (mode, custom)。文件缺失/损坏/值非法一律退回 ('auto','')。"""
    path = alias_path()
    try:
        stat = os.stat(path)
        stamp = (path, stat.st_mtime, stat.st_size)
    except OSError:
        stamp = (path, None, None)
    if stamp == _ALIAS_CACHE['stamp']:
        return _ALIAS_CACHE['value']
    mode, custom = 'auto', ''
    if stamp[1] is not None:
        data = None
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = None
        if isinstance(data, dict):
            picked = str(data.get('mode') or '').strip().lower()
            if picked in ALIAS_MODES:
                mode = picked
            custom = _usable_alias(data.get('custom'))
            if mode == 'custom' and not custom:
                mode = 'auto'          # 自定义名失效就回到自动，绝不显示半个名字
    value = (mode, custom)
    _ALIAS_CACHE['stamp'] = stamp
    _ALIAS_CACHE['value'] = value
    return value


def save_device_alias(mode, custom='', clear=False):
    """写用户选择，返回 (ok, error)。

    clear=True 表示「删除自定义名」：把存着的名字一起清掉，再切回指定方式。
    先写临时文件再 replace，免得断电/并发读留下半个 JSON。
    """
    mode = str(mode or '').strip().lower()
    if mode not in ALIAS_MODES:
        return False, '未知的显示方式'
    old_custom = device_alias()[1]
    if mode == 'custom':
        text = _usable_alias(custom)
        if not text:
            return False, '请填写 1~%d 个字符的设备名' % ALIAS_MAX
    else:
        text = '' if clear else old_custom   # 切走时保留，方便以后切回来
    path = alias_path()
    tmp = path + '.tmp'
    try:
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump({'mode': mode, 'custom': text}, handle,
                      ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as exc:
        return False, '写入失败：%s' % (exc,)
    _ALIAS_CACHE['stamp'] = None         # 下次读重新取 stamp，立刻生效
    return True, ''


def device_info(nt=None):
    """展示用设备名，返回 {name, model, src, host, fallback, mode, custom}。

    优先级：用户选了 custom → 用户名字；选了 host → 系统名；
    否则按自动链：硬件型号 → 主机名 → 「未知设备」。
    `src` 标明最终用的是哪一路（dt/dmi/wmi/baseboard/host/custom），
    `fallback=True` 只表示「自动链走到了主机名兜底」，用户主动选 host 不算兜底。
    """
    model, src = hardware_model(nt)
    host = sys_host()
    mode, custom = device_alias()
    base = {'model': model, 'host': host, 'mode': mode, 'custom': custom}
    if mode == 'custom' and custom:
        base.update({'name': custom, 'src': 'custom', 'fallback': False})
        return base
    if mode == 'host':
        base.update({'name': host or '未知设备',
                     'src': 'host' if host else '', 'fallback': not host})
        return base
    if model:
        base.update({'name': model, 'src': src, 'fallback': False})
        return base
    base.update({'name': host or '未知设备', 'src': 'host' if host else '',
                 'fallback': True})
    return base


# ---------------------------------------------------------------- 探测
def detect_platform(nt=None, machine=None, kernel=None):
    """探测当前设备，返回 id / family / 展示名 / 设备名 / 架构 / 内核。

    family 只有两值：'arm' | 'x86'。PPI 就是按它二选一。
    nt / machine / kernel 只在离线回归里传（喂夹具），真机一律自动取。
    """
    nt = (os.name == 'nt' or sys.platform.startswith('win')) if nt is None else nt
    info = {'id': 'linux', 'family': 'x86', 'label': 'Linux', 'device': '',
            'arch': machine if machine is not None else _machine(),
            'kernel': '', 'kodi': '', 'host': ''}
    info['host'] = _host()
    if kernel is not None:
        info['kernel'] = kernel
    else:
        try:
            info['kernel'] = os.uname().release
        except Exception:
            pass

    if nt:
        label, full, nt_ver = _windows_version()
        dev = device_info(True)
        info.update({'id': 'windows', 'family': 'x86', 'label': label,
                     'full': full,
                     'arch': info['arch'] or ('x86_64' if sys.maxsize > 2 ** 32
                                              else 'x86'),
                     'kernel': nt_ver or info['kernel'],
                     'device': dev['name'],
                     'device_model': dev['model'],
                     'device_src': dev['src'],
                     'device_fallback': dev['fallback']})
        return info

    rel = _os_release()
    name = rel.get('NAME', 'Linux')
    version = rel.get('VERSION_ID', '') or rel.get('VERSION', '')
    low = name.lower()
    if 'coreelec' in low:
        info['id'] = 'coreelec'
    elif 'libreelec' in low:
        info['id'] = 'libreelec'
    else:
        info['id'] = 'linux'
    # 同一个 id（coreelec）也可能跑在 x86 上，所以 family 只看 CPU 架构
    arch = (info['arch'] or '').lower()
    info['family'] = 'arm' if any(m in arch for m in MACRO_ARM) else 'x86'
    short = re.split(r'[\s(]', version or '')[0]
    info['label'] = (name + (' ' + short if short else '')).strip()
    info['full'] = rel.get('PRETTY_NAME') or info['label']

    dev = device_info(False)
    info['device'] = dev['name']
    info['device_model'] = dev['model']
    info['device_src'] = dev['src']
    info['device_fallback'] = dev['fallback']
    # Amlogic 的 model 往往只写厂商名，SoC 看 compatible
    compat = _clean(_read_text(DT_DIR + 'compatible'))
    info['soc'] = ''
    if compat:
        parts = compat.replace(',', ' ').split()
        if parts:
            head = parts[0].title()
            info['soc'] = _clean(head + (' ' + parts[1] if len(parts) > 1 else ''))
    return info


# ---------------------------------------------------------------- 落地
def profile_dir():
    """addon 的 userdata 目录（真机才写盘）。

    离线回归 / 没有 xbmcaddon 时返回空串 —— 绝不能把身份证写进插件目录，
    否则那文件会被打进发布包。"""
    try:
        raw = xbmcaddon.Addon(ADDON_ID).getAddonInfo('profile') or ''
    except Exception:
        raw = ''
    if not raw:
        return ''
    try:
        import xbmcvfs
        raw = xbmcvfs.translatePath(raw)
    except Exception:
        pass
    return raw if os.path.isabs(raw) else ''


def profile_path():
    folder = profile_dir()
    return os.path.join(folder, PROFILE_NAME) if folder else ''


def load():
    """读安装时写下的身份证；没有 / 版本不符 / 文件坏了，就重新探测并写回。

    返回的 dict 一定带 id、family、arch、label、device、kernel。
    环境变量 ELEC_PLATFORM=arm|x86 可以强制指定（离线回归用，不写盘）。
    """
    forced = (os.environ.get('ELEC_PLATFORM') or '').strip().lower()
    if forced in ('arm', 'x86'):
        info = probe()
        info['family'] = forced
        info['forced'] = True
        return info
    path = profile_path()
    data = None
    if path:
        try:
            with open(path, 'r', encoding='utf-8') as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = None
    if (not isinstance(data, dict) or data.get('profile_version') != PROFILE_VERSION
            or data.get('family') not in ('arm', 'x86')):
        data = probe()
        save(data)
    return data


def probe():
    """安装/首次启动时执行：探测 + 补上写盘时间，写成可缓存的身份证。"""
    info = detect_platform()
    info['profile_version'] = PROFILE_VERSION
    try:
        import time
        info['detected_at'] = time.strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        info['detected_at'] = ''
    return info


def save(info):
    path = profile_path()
    if not path:
        return False
    try:
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder)
    except OSError:
        pass
    try:
        with open(path, 'w', encoding='utf-8') as handle:
            json.dump(info, handle, ensure_ascii=False, indent=1, sort_keys=True)
        return True
    except OSError:
        return False


def sync_device_into_profile():
    """改名后把 device* 字段写回 platform.json，让 PPI 与顶栏用同一个名字。

    只改设备相关字段，不碰 family / arch / kernel 这些探测结论；
    身份证不存在或读不出来就返回 False（下次启动重新探测时会自然带上新名字）。
    PPI 是另一个进程，写文件只保证「下次加载一致」，要让正在跑的 PPI 立刻跟上，
    盒子那边还得重载一次插件（小主机 与 ARM 都是如此）。
    """
    path = profile_path()
    if not path:
        return False
    try:
        with open(path, 'r', encoding='utf-8') as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    dev = device_info()
    data['device'] = dev['name']
    data['device_model'] = dev['model']
    data['device_src'] = dev['src']
    data['device_fallback'] = dev['fallback']
    data['device_mode'] = dev['mode']
    return save(data)


def ensure(log=None):
    """安装/服务启动时调用一次：缺身份证就现探一份。"""
    info = load()
    if log:
        log('platform: %s / %s (%s, %s) -> %s'
            % (info.get('id'), info.get('label'), info.get('arch'),
               info.get('family'), profile_path()))
    return info
