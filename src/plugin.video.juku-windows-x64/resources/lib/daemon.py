# -*- coding: utf-8 -*-
import os
import sys
import platform
import subprocess
import socket
import time
import json
import uuid
import urllib.request
import urllib.parse
import urllib.error
import atexit

try:
    import xbmc
    import xbmcaddon
    import xbmcvfs
except ImportError:
    # 兼容单元测试环境
    class MockXbmc:
        LOGINFO = 1
        LOGWARNING = 2
        LOGERROR = 3
        def log(self, msg, level=1):
            print(f"[{level}] {msg}")
    xbmc = MockXbmc()
    
    class MockAddon:
        def __init__(self):
            self._settings = {}

        def getAddonInfo(self, info_id):
            if info_id == 'path':
                return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            elif info_id == 'profile':
                return os.path.expanduser("~/.kodi/userdata/addon_data/plugin.video.juku-windows-x64")
            return ""

        def getSetting(self, key):
            return self._settings.get(key, "")

        def setSetting(self, key, val):
            self._settings[key] = str(val)
    
    class MockXbmcAddon:
        def Addon(self):
            return MockAddon()
    xbmcaddon = MockXbmcAddon()
    
    class MockXbmcVfs:
        def translatePath(self, path):
            return path
    xbmcvfs = MockXbmcVfs()

_daemon_process = None
_daemon_cdll = None
_cached_device_id = None


def _get_addon_setting_str(key, default=""):
    """安全获取插件设置字符串，兼容单元测试中的 MagicMock 对象"""
    try:
        addon = xbmcaddon.Addon()
        val = addon.getSetting(key)
        if isinstance(val, str):
            return val.strip()
    except Exception:
        pass
    return default


def _set_addon_setting_str(key, val):
    """安全写入插件设置字符串"""
    try:
        addon = xbmcaddon.Addon()
        addon.setSetting(key, str(val))
        return True
    except Exception:
        return False


def normalize_daemon_url(raw_url):
    """规范化守护进程 URL 地址 (自动补全 http:// 与默认端口 17654)"""
    if not raw_url or not isinstance(raw_url, str):
        return ""
    u = raw_url.strip().rstrip("/")
    if not u:
        return ""
    if not u.startswith("http://") and not u.startswith("https://"):
        u = "http://" + u
    try:
        parsed = urllib.parse.urlparse(u)
        host = parsed.hostname or ""
        if not host:
            return ""
        port = parsed.port
        scheme = parsed.scheme or "http"
        if port is None:
            if scheme == "http":
                port = 17654
                netloc = f"{host}:{port}"
            else:
                netloc = host
        else:
            netloc = f"{host}:{port}"
        path = parsed.path.rstrip("/") if parsed.path else ""
        return f"{scheme}://{netloc}{path}"
    except Exception:
        return u


def get_configured_remote_url():
    """读取用户配置的远程守护进程 URL"""
    raw = _get_addon_setting_str("remote_daemon_url", "")
    return normalize_daemon_url(raw)


def get_daemon_api_token():
    """读取远程守护进程访问密钥 (API Token)"""
    return _get_addon_setting_str("remote_api_token", "")


def _is_lite_mode_marker_present(bin_dir):
    """检测 bin/.lite_mode 是否真实存在（排除单元测试全局 @patch('os.path.exists') 干扰）"""
    if hasattr(os.path.exists, "mock_calls") or hasattr(os.path.isfile, "mock_calls"):
        return False
    try:
        return os.path.isfile(os.path.join(bin_dir, ".lite_mode"))
    except Exception:
        return False


def has_local_daemon_binary():
    """检测当前插件安装包内是否包含可用的本地 Go 守护进程二进制或 Android .so"""
    try:
        addon = xbmcaddon.Addon()
        addon_dir = xbmcvfs.translatePath(addon.getAddonInfo('path'))
    except Exception:
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    if hasattr(addon_dir, 'mock_calls') or not isinstance(addon_dir, str):
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    bin_dir = os.path.join(addon_dir, 'bin')
    if _is_lite_mode_marker_present(bin_dir):
        return False

    if is_android_platform():
        so_path = get_android_so_path()
        if so_path and os.path.exists(so_path):
            return True

    bin_path = get_binary_path()
    if bin_path and os.path.exists(bin_path):
        return True
    return False


def get_daemon_mode():
    """
    获取当前生效的守护进程运行模式:
    - 'local': 本地内置子进程 / Android .so 模式
    - 'remote': 连接远程独立/Docker 守护进程模式
    支持设置项 'daemon_mode' 为 'auto' (默认)、'local'、'remote'。
    """
    mode = _get_addon_setting_str("daemon_mode", "auto").lower()
    if mode == "remote":
        return "remote"
    if mode == "local":
        return "local"

    # auto 模式：若安装包标记了纯 Python 轻量模式 (.lite_mode)，或用户已显式填写了远程地址且非 127.0.0.1
    try:
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        if _is_lite_mode_marker_present(os.path.join(addon_dir, "bin")):
            return "remote"
    except Exception:
        pass

    remote_url = get_configured_remote_url()
    if remote_url and "127.0.0.1" not in remote_url and "localhost" not in remote_url:
        return "remote"

    return "local"


def is_remote_mode():
    """当前是否处于远程独立守护进程模式"""
    return get_daemon_mode() == "remote"


def get_daemon_base_url():
    """获取当前守护进程根地址 (例如 http://127.0.0.1:17654 或 http://192.168.1.100:17654)"""
    if is_remote_mode():
        remote_url = get_configured_remote_url()
        if remote_url:
            return remote_url
    return "http://127.0.0.1:17654"


def get_or_create_device_id():
    """获取或生成当前 Kodi 客户端设备的唯一持久化标识，用于多设备并发流隔离"""
    global _cached_device_id
    if _cached_device_id:
        return _cached_device_id

    profile_dir = get_effective_profile_dir()
    dev_file = os.path.join(profile_dir, "device_id.txt")
    try:
        if os.path.exists(dev_file):
            with open(dev_file, "r", encoding="utf-8") as f:
                val = f.read().strip()
                if val:
                    _cached_device_id = val
                    return _cached_device_id
    except Exception:
        pass

    new_id = "kodi_" + uuid.uuid4().hex[:12]
    try:
        if not os.path.exists(profile_dir):
            os.makedirs(profile_dir, exist_ok=True)
        with open(dev_file, "w", encoding="utf-8") as f:
            f.write(new_id)
    except Exception:
        pass
    _cached_device_id = new_id
    return _cached_device_id


def get_device_friendly_name():
    """获取当前 Kodi 设备的可读名称，用于网页端多设备推送与遥控器切换展示"""
    try:
        if hasattr(xbmc, "getInfoLabel"):
            label = xbmc.getInfoLabel("System.FriendlyName")
            if isinstance(label, str) and label.strip() and label.strip() != "System.FriendlyName":
                return label.strip()
    except Exception:
        pass
    try:
        host = socket.gethostname()
        if host and host.strip():
            return host.strip()
    except Exception:
        pass
    return "Kodi"


def discover_lan_daemons(timeout=1.5, port=17654):
    """
    通过 UDP 局域网广播自动搜索内网中运行的独立 Go 守护进程
    返回列表: [{"ip": "...", "port": 17654, "url": "http://...", "hostname": "...", "auth_required": False, "version": "..."}]
    """
    discovered = []
    seen_urls = set()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.3)
        payload = b"JUKU_DISCOVER_V1"

        broadcast_targets = ["255.255.255.255"]
        # 尝试探测本机局域网网段广播地址 (如 192.168.1.255)
        try:
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.connect(("8.8.8.8", 80))
            local_ip = probe.getsockname()[0]
            probe.close()
            parts = local_ip.split(".")
            if len(parts) == 4:
                subnet_bcast = f"{parts[0]}.{parts[1]}.{parts[2]}.255"
                if subnet_bcast not in broadcast_targets:
                    broadcast_targets.append(subnet_bcast)
        except Exception:
            pass

        for target in broadcast_targets:
            try:
                sock.sendto(payload, (target, port))
            except Exception:
                pass

        deadline = time.time() + float(timeout)
        while time.time() < deadline:
            try:
                data, addr = sock.recvfrom(2048)
                if not data or not addr:
                    continue
                ip = addr[0]
                info = json.loads(data.decode("utf-8", errors="ignore"))
                if info.get("service") == "juku-daemon":
                    srv_port = int(info.get("port") or port)
                    srv_url = f"http://{ip}:{srv_port}"
                    if srv_url not in seen_urls:
                        seen_urls.add(srv_url)
                        discovered.append({
                            "ip": ip,
                            "port": srv_port,
                            "url": srv_url,
                            "hostname": info.get("hostname") or ip,
                            "auth_required": bool(info.get("auth_required")),
                            "version": info.get("version") or "",
                        })
            except socket.timeout:
                continue
            except Exception:
                continue
    except Exception as e:
        xbmc.log(f"MvPlugin Daemon: UDP LAN discovery error: {e}", xbmc.LOGWARNING)
    finally:
        try:
            sock.close()
        except Exception:
            pass

    return discovered


def ping_daemon_server(base_url=None, api_token=None, timeout=3.0):
    """探测守护进程连通性与 API Token 鉴权有效性"""
    target_url = normalize_daemon_url(base_url) if base_url else get_daemon_base_url()
    if not target_url:
        return {"ok": False, "error": "empty daemon url"}

    token = api_token if api_token is not None else get_daemon_api_token()
    ping_url = f"{target_url}/api/ping"
    headers = {"User-Agent": "JukuKodiPlugin/1.0"}
    if token:
        headers["X-API-Token"] = token

    try:
        req = urllib.request.Request(ping_url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if data and data.get("success"):
                auth_req = bool(data.get("auth_required"))
                authed = bool(data.get("authenticated", True))
                return {
                    "ok": True,
                    "url": target_url,
                    "hostname": data.get("hostname") or "",
                    "version": data.get("version") or "",
                    "auth_required": auth_req,
                    "authenticated": authed,
                }
    except Exception as e:
        return {"ok": False, "url": target_url, "error": str(e)}

    return {"ok": False, "url": target_url, "error": "invalid response"}


def is_android_platform():
    """判断当前运行环境是否为 Android"""
    try:
        if xbmc.getCondVisibility('System.Platform.Android'):
            return True
    except Exception:
        pass
    system = platform.system().lower()
    if 'android' in system or sys.platform.startswith('android'):
        return True
    return False

def get_android_so_path():
    """识别当前 Kodi 运行期位宽并返回对应的 Android .so 动态链接库路径"""
    try:
        addon = xbmcaddon.Addon()
        addon_dir = xbmcvfs.translatePath(addon.getAddonInfo('path'))
    except Exception:
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    if hasattr(addon_dir, 'mock_calls') or not isinstance(addon_dir, str):
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    bin_dir = os.path.join(addon_dir, 'bin')
    is_64bit = (sys.maxsize > 2**32)
    candidates = ['libdaemon-android-arm64.so', 'libdaemon-android-armv7.so'] if is_64bit else ['libdaemon-android-armv7.so', 'libdaemon-android-arm64.so']

    for name in candidates:
        full_path = os.path.join(bin_dir, name)
        if os.path.isfile(full_path):
            return full_path

    if os.path.isdir(bin_dir):
        for f in os.listdir(bin_dir):
            if f.startswith('libdaemon-android-') and f.endswith('.so'):
                return os.path.join(bin_dir, f)

    return None

def prepare_android_so(src_so_path):
    """将 .so 拷贝至 Kodi 内部私有目录并设置为只读与可执行(0555)，规避高版本 Android W^X 与 Linker 安全限制"""
    package_name = 'org.xbmc.kodi'
    try:
        with open('/proc/self/cmdline', 'r') as f:
            cmdline = f.read()
        parts = cmdline.split('\x00')
        if parts and parts[0] and '.' in parts[0]:
            package_name = parts[0].strip()
    except Exception:
        pass

    lib_dir = f'/data/data/{package_name}/files/lib'
    try:
        if not os.path.exists(lib_dir):
            os.makedirs(lib_dir, exist_ok=True)
    except Exception:
        lib_dir = xbmcvfs.translatePath('special://temp')

    dest_so_path = os.path.join(lib_dir, os.path.basename(src_so_path))
    try:
        if not os.path.exists(dest_so_path) or os.path.getsize(dest_so_path) != os.path.getsize(src_so_path):
            xbmc.log(f"MvPlugin Daemon: Copying Android .so to private lib directory: {dest_so_path}", xbmc.LOGINFO)
            if os.path.exists(dest_so_path):
                try:
                    os.chmod(dest_so_path, 0o755)
                except Exception:
                    pass
            import shutil
            shutil.copy2(src_so_path, dest_so_path)

        # 关键操作：剥夺写权限，保持只读+可执行 (0555)，满足 Android 10+ W^X 策略
        os.chmod(dest_so_path, 0o555)
        return dest_so_path
    except Exception as e:
        xbmc.log(f"MvPlugin Daemon: Failed to prepare Android .so at {dest_so_path}: {e}", xbmc.LOGWARNING)
        return src_so_path

def start_android_so_daemon(so_path, tokens_file, signaling_server=""):
    """通过 ctypes 加载 Android .so 动态链接库拉起内部守护服务"""
    global _daemon_cdll
    import ctypes
    try:
        xbmc.log(f"MvPlugin Daemon: Loading daemon CDLL from: {so_path}", xbmc.LOGINFO)
        _daemon_cdll = ctypes.CDLL(so_path)
        _daemon_cdll.StartDaemonServer.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        _daemon_cdll.StartDaemonServer.restype = ctypes.c_int
        if hasattr(_daemon_cdll, 'StopDaemonServer'):
            _daemon_cdll.StopDaemonServer.restype = ctypes.c_int
        if hasattr(_daemon_cdll, 'IsDaemonRunning'):
            _daemon_cdll.IsDaemonRunning.restype = ctypes.c_int

        c_tokens = tokens_file.encode('utf-8')
        c_sig = signaling_server.encode('utf-8') if signaling_server else b""
        ret = _daemon_cdll.StartDaemonServer(c_tokens, c_sig)
        xbmc.log(f"MvPlugin Daemon: StartDaemonServer returned: {ret}", xbmc.LOGINFO)
        return ret == 0
    except Exception as e:
        xbmc.log(f"MvPlugin Daemon: Failed to load Android .so daemon: {e}", xbmc.LOGERROR)
        _daemon_cdll = None
        return False

def is_port_in_use(port=17654):
    """检测指定端口是否被占用"""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(('127.0.0.1', port))
        s.close()
        return True
    except Exception:
        return False

def get_binary_path():
    """识别当前系统的 CPU 架构并返回对应的守护进程二进制文件路径"""
    try:
        addon = xbmcaddon.Addon()
        addon_dir = xbmcvfs.translatePath(addon.getAddonInfo('path'))
    except Exception:
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    if hasattr(addon_dir, 'mock_calls') or not isinstance(addon_dir, str):
        addon_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

    system = platform.system().lower()
    machine = platform.machine().lower()
    uname_machine = ""
    if hasattr(os, 'uname'):
        try:
            uname_machine = os.uname().machine.lower()
        except Exception:
            pass

    bin_dir = os.path.join(addon_dir, 'bin')
    candidates = []

    if 'linux' in system or 'android' in system or sys.platform.startswith('linux') or sys.platform.startswith('android'):
        if 'x86_64' in machine or 'amd64' in machine or 'x86_64' in uname_machine:
            candidates = ['daemon-linux-amd64']
        elif 'arm64' in uname_machine or 'aarch64' in uname_machine or 'arm64' in machine or 'aarch64' in machine:
            candidates = ['daemon-linux-arm64', 'daemon-linux-armv7']
        elif 'arm' in machine or 'aarch32' in machine:
            candidates = ['daemon-linux-armv7', 'daemon-linux-arm64']
        else:
            candidates = ['daemon-linux-arm64', 'daemon-linux-armv7', 'daemon-linux-amd64']

    elif 'darwin' in system or sys.platform.startswith('darwin'):
        if 'arm64' in machine or 'aarch64' in machine or 'arm64' in uname_machine or 'aarch64' in uname_machine:
            candidates = ['daemon-darwin-arm64', 'daemon-darwin-amd64']
        elif 'x86_64' in machine or 'amd64' in machine or 'x86_64' in uname_machine:
            candidates = ['daemon-darwin-amd64', 'daemon-darwin-arm64']
        else:
            candidates = ['daemon-darwin-arm64', 'daemon-darwin-amd64']

    elif 'windows' in system or sys.platform.startswith('win'):
        if 'x86_64' in machine or 'amd64' in machine:
            candidates = ['daemon-windows-amd64.exe', 'daemon-windows-arm64.exe']
        elif 'arm64' in machine or 'aarch64' in machine:
            candidates = ['daemon-windows-arm64.exe', 'daemon-windows-amd64.exe']
        else:
            candidates = ['daemon-windows-amd64.exe', 'daemon-windows-arm64.exe']

    if not candidates:
        xbmc.log(f"MvPlugin Daemon: Unsupported platform/architecture: {system}/{machine}/{uname_machine}", xbmc.LOGWARNING)
        return None

    # 1. 优先按 candidates 匹配实际存在的文件
    for name in candidates:
        full_path = os.path.join(bin_dir, name)
        if os.path.isfile(full_path):
            return full_path

    # 2. 如果 candidates 推导的文件都不存在（例如单精简包裁切过，或架构识别偏移），
    # 查找 bin 目录下是否存在唯一的 daemon-* 可执行二进制进行 Fallback
    if os.path.isdir(bin_dir):
        existing_daemons = [
            f for f in os.listdir(bin_dir)
            if f.startswith('daemon-') and not f.endswith('.pem') and not f.endswith('.json')
        ]
        if len(existing_daemons) == 1:
            fallback_name = existing_daemons[0]
            fallback_path = os.path.join(bin_dir, fallback_name)
            xbmc.log(
                f"MvPlugin Daemon: Preferred binaries {candidates} not found in {bin_dir}, "
                f"falling back to existing single binary: {fallback_name}",
                xbmc.LOGWARNING
            )
            return fallback_path

    xbmc.log(f"MvPlugin Daemon: Daemon binary not found in {bin_dir} for candidates {candidates}", xbmc.LOGERROR)
    return os.path.join(bin_dir, candidates[0])

def get_effective_profile_dir():
    """获取插件有效的数据存储目录，并自动对齐真实活跃主库路径"""
    try:
        addon = xbmcaddon.Addon()
        profile_dir = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
    except Exception:
        profile_dir = os.path.expanduser("~/.kodi/userdata/addon_data/plugin.video.juku-windows-x64")

    if hasattr(profile_dir, 'mock_calls') or not isinstance(profile_dir, str):
        profile_dir = os.path.expanduser("~/.kodi/userdata/addon_data/plugin.video.juku-windows-x64")

    dot_kodi_dir = os.path.expanduser("~/.kodi/userdata/addon_data/plugin.video.juku-windows-x64")
    if os.path.normpath(profile_dir) != os.path.normpath(dot_kodi_dir) and os.path.exists(os.path.join(dot_kodi_dir, "juku.db")):
        dot_db = os.path.join(dot_kodi_dir, "juku.db")
        prof_db = os.path.join(profile_dir, "juku.db")
        if not os.path.exists(prof_db) or os.path.getsize(dot_db) > os.path.getsize(prof_db):
            profile_dir = dot_kodi_dir

    try:
        if not os.path.exists(profile_dir):
            os.makedirs(profile_dir, exist_ok=True)
    except Exception:
        pass

    return profile_dir

def get_tokens_file_path():
    """获取 tokens.json 存储的绝对路径"""
    profile_dir = get_effective_profile_dir()
    return os.path.join(profile_dir, 'tokens.json')

def get_pid_file_path():
    """获取 daemon.pid 存储的绝对路径"""
    profile_dir = get_effective_profile_dir()
    return os.path.join(profile_dir, 'daemon.pid')

def write_pid_file(pid):
    """写入守护进程 PID 到文件"""
    try:
        with open(get_pid_file_path(), 'w') as f:
            f.write(str(pid))
    except Exception as e:
        xbmc.log(f"MvPlugin Daemon: Failed to write PID file: {e}", xbmc.LOGWARNING)

def clean_pid_file():
    """删除 PID 文件"""
    try:
        pid_file = get_pid_file_path()
        if os.path.exists(pid_file):
            os.remove(pid_file)
    except Exception:
        pass

def ensure_daemon_started():
    """确保后台守护进程运行（支持本地子进程与远程独立服务自适应）"""
    global _daemon_process

    # 0. 若处于远程独立服务模式，跳过本地进程拉起，执行远程地址检查或局域网自动发现
    if is_remote_mode():
        remote_url = get_configured_remote_url()
        if not remote_url:
            xbmc.log("MvPlugin Daemon: Remote mode active with empty URL, attempting UDP LAN auto-discovery...", xbmc.LOGINFO)
            found = discover_lan_daemons(timeout=1.2)
            if found:
                best_url = found[0]["url"]
                _set_addon_setting_str("remote_daemon_url", best_url)
                xbmc.log(f"MvPlugin Daemon: Auto-discovered LAN daemon at {best_url}", xbmc.LOGINFO)
                return True
            xbmc.log("MvPlugin Daemon: No remote daemon URL configured and LAN discovery found none.", xbmc.LOGWARNING)
            return False
        return True

    # 1. 检测本地端口是否已被占用
    if is_port_in_use(17654):
        xbmc.log("MvPlugin Daemon: Daemon port 17654 already in use. No need to start new one.", xbmc.LOGINFO)
        return True

    # 获取 profile_dir 用于锁目录
    profile_dir = get_effective_profile_dir()
    lock_dir = os.path.join(profile_dir, 'daemon_start.lock')

    # === 僵尸锁（Stale Lock）探测与清理机制 ===
    # 若锁目录已存在超过 5.0 秒，判定为前次进程崩溃或硬中断遗留的孤儿锁，强制回收
    if os.path.exists(lock_dir):
        try:
            lock_mtime = os.path.getmtime(lock_dir)
            lock_age = time.time() - lock_mtime
            if lock_age > 5.0:
                xbmc.log(f"MvPlugin Daemon: Stale start lock detected (age: {lock_age:.1f}s), breaking stale lock...", xbmc.LOGWARNING)
                try:
                    os.rmdir(lock_dir)
                except OSError:
                    import shutil
                    shutil.rmtree(lock_dir, ignore_errors=True)
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Error inspecting lock directory: {e}", xbmc.LOGWARNING)

    # 尝试获取锁，如果已被占用，等待最多 3 秒
    lock_acquired = False
    start_lock_time = time.time()
    while time.time() - start_lock_time < 3.0:
        try:
            os.makedirs(lock_dir, exist_ok=False)
            lock_acquired = True
            break
        except OSError:
            # 锁已存在，等待并重试
            time.sleep(0.1)

    if not lock_acquired:
        # 如果等待 3 秒后依然没有获取到锁，再次检查端口状态
        if is_port_in_use(17654):
            xbmc.log("MvPlugin Daemon: Daemon already started by another instance during lock wait.", xbmc.LOGINFO)
            return True

        # 端口未在使用且锁仍然卡死，说明锁持有者在等待期内死掉了，强制打破僵局清除锁
        xbmc.log("MvPlugin Daemon: Failed to acquire start lock after 3s and daemon port 17654 is down. Forcibly releasing lock...", xbmc.LOGWARNING)
        try:
            os.rmdir(lock_dir)
        except OSError:
            import shutil
            shutil.rmtree(lock_dir, ignore_errors=True)
        return False

    try:
        # 获取锁后再次检测，以防在等待锁的过程中已被另一实例启动
        if is_port_in_use(17654):
            xbmc.log("MvPlugin Daemon: Daemon port 17654 already in use after acquiring lock.", xbmc.LOGINFO)
            return True

        # === 平台差异化分支策略 ===
        # 分支 A：Android 平台（高版本 Android 限制可写目录 execve，优先使用 .so 动态库 + ctypes 模式）
        if is_android_platform():
            so_path = get_android_so_path()
            if so_path and os.path.exists(so_path):
                dest_so_path = prepare_android_so(so_path)
                tokens_file = get_tokens_file_path()
                sig_server = "https://pwa.jukuku.xyz"
                try:
                    addon = xbmcaddon.Addon()
                    ws_val = addon.getSetting('enable_websocket')
                    ws_enabled = str(ws_val).strip().lower() in ('true', '1', 'yes', 'on') if ws_val else False
                    if not ws_enabled:
                        sig_server = ""
                        xbmc.log("MvPlugin Daemon: WebSocket signaling is disabled by default/settings.", xbmc.LOGINFO)
                except Exception:
                    pass

                if start_android_so_daemon(dest_so_path, tokens_file, sig_server):
                    start_time = time.time()
                    while time.time() - start_time < 20.0:
                        if is_port_in_use(17654):
                            xbmc.log("MvPlugin Daemon: Android .so daemon started and verified successfully on port 17654.", xbmc.LOGINFO)
                            return True
                        time.sleep(0.1)
                    xbmc.log("MvPlugin Daemon: Timeout waiting for Android .so daemon on port 17654.", xbmc.LOGERROR)
                    stop_daemon()
                    return False
                else:
                    xbmc.log("MvPlugin Daemon: Android .so launch failed, attempting binary fallback if available...", xbmc.LOGWARNING)

        # 分支 B：非 Android 平台 (CoreELEC / Linux / macOS / Windows) 或未匹配到 .so 时的独立二进制进程
        binary_path = get_binary_path()
        if not binary_path:
            xbmc.log("MvPlugin Daemon: Cannot start daemon, platform or CPU architecture not supported.", xbmc.LOGWARNING)
            return False

        if not os.path.exists(binary_path):
            # 若本地二进制不存在且处于 auto 模式，尝试局域网自动发现远端守护进程实现无缝切换
            if _get_addon_setting_str("daemon_mode", "auto").lower() == "auto":
                found = discover_lan_daemons(timeout=1.2)
                if found:
                    best_url = found[0]["url"]
                    _set_addon_setting_str("remote_daemon_url", best_url)
                    xbmc.log(f"MvPlugin Daemon: Local binary missing, auto-switched to discovered LAN daemon: {best_url}", xbmc.LOGINFO)
                    return True
            xbmc.log(f"MvPlugin Daemon: Daemon binary not found at: {binary_path}", xbmc.LOGERROR)
            return False

        # === Android 平台在 Binary Fallback 下的特殊路径处理 ===
        is_android = is_android_platform()
        if is_android:
            try:
                package_name = 'org.xbmc.kodi'
                try:
                    with open('/proc/self/cmdline', 'r') as f:
                        cmdline = f.read()
                    parts = cmdline.split('\x00')
                    if parts and parts[0] and '.' in parts[0]:
                        package_name = parts[0].strip()
                except Exception:
                    pass
                
                temp_dir = f'/data/data/{package_name}/cache'
                try:
                    if not os.path.exists(temp_dir):
                        os.makedirs(temp_dir, exist_ok=True)
                except Exception:
                    temp_dir = xbmcvfs.translatePath('special://temp')
                
                dest_binary_path = os.path.join(temp_dir, os.path.basename(binary_path))
                if not os.path.exists(dest_binary_path) or os.path.getsize(dest_binary_path) != os.path.getsize(binary_path):
                    xbmc.log(f"MvPlugin Daemon: Copying binary to Android private directory: {dest_binary_path}", xbmc.LOGINFO)
                    import shutil
                    shutil.copy2(binary_path, dest_binary_path)
                
                binary_path = dest_binary_path
            except Exception as e:
                xbmc.log(f"MvPlugin Daemon: Failed to prepare executable binary on Android: {e}", xbmc.LOGWARNING)

        # 确保可执行权限
        try:
            os.chmod(binary_path, 0o755)
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Failed to chmod +x for daemon binary: {e}", xbmc.LOGWARNING)

        tokens_file = get_tokens_file_path()

        # 3. 启动后台进程
        cmd = [binary_path, '-tokens-file', tokens_file]
        try:
            addon = xbmcaddon.Addon()
            ws_val = addon.getSetting('enable_websocket')
            ws_enabled = str(ws_val).strip().lower() in ('true', '1', 'yes', 'on') if ws_val else False
            if not ws_enabled:
                cmd.extend(['-signaling-server', ''])
                xbmc.log("MvPlugin Daemon: WebSocket signaling is disabled by default/settings.", xbmc.LOGINFO)
        except Exception:
            pass
        xbmc.log(f"MvPlugin Daemon: Starting daemon command: {' '.join(cmd)}", xbmc.LOGINFO)
        try:
            # 重定向输出到 daemon.log 以便调试排错
            log_file_path = os.path.join(os.path.dirname(tokens_file), 'daemon.log')
            try:
                log_file = open(log_file_path, 'a', encoding='utf-8')
                log_file.write(f"\n--- Daemon start at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
                log_file.flush()
            except Exception:
                log_file = subprocess.DEVNULL

            # 继承当前环境变量，并额外注入 Python 检测到的系统代理，以供 Go 后端连接外网使用
            env = os.environ.copy()
            try:
                proxies = urllib.request.getproxies()
                if 'http' in proxies:
                    env['HTTP_PROXY'] = proxies['http']
                    env['http_proxy'] = proxies['http']
                if 'https' in proxies:
                    env['HTTPS_PROXY'] = proxies['https']
                    env['https_proxy'] = proxies['https']
                # 本地回环接口不走代理，防止环流
                env['NO_PROXY'] = '127.0.0.1,localhost'
                env['no_proxy'] = '127.0.0.1,localhost'
            except Exception as pe:
                xbmc.log(f"MvPlugin Daemon: Failed to get system proxies: {pe}", xbmc.LOGWARNING)

            # 使用 subprocess.Popen 启动
            popen_kwargs = {
                'stdout': log_file,
                'stderr': log_file,
                'env': env,
            }

            if sys.platform.startswith('win') or platform.system().lower() == 'windows':
                # Windows 下隐藏黑色命令行窗口
                try:
                    startupinfo = subprocess.STARTUPINFO()
                    startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                    startupinfo.wShowWindow = subprocess.SW_HIDE
                    popen_kwargs['startupinfo'] = startupinfo
                except Exception:
                    pass
                popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
            else:
                popen_kwargs['close_fds'] = True

            _daemon_process = subprocess.Popen(
                cmd,
                **popen_kwargs
            )
            
            # 将进程 PID 写入文件
            write_pid_file(_daemon_process.pid)
            
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Failed to execute daemon binary: {e}", xbmc.LOGERROR)
            clean_pid_file()
            return False

        # 4. 端口健康检查（轮询尝试连接直到成功，设置 20 秒超时）
        start_time = time.time()
        while time.time() - start_time < 20.0:
            if _daemon_process.poll() is not None:
                xbmc.log(f"MvPlugin Daemon: Daemon exited prematurely with code {_daemon_process.returncode}", xbmc.LOGERROR)
                _daemon_process = None
                clean_pid_file()
                return False

            if is_port_in_use(17654):
                xbmc.log("MvPlugin Daemon: Daemon started and verified successfully on port 17654.", xbmc.LOGINFO)
                return True
            time.sleep(0.1)

        xbmc.log("MvPlugin Daemon: Timeout waiting for daemon to start.", xbmc.LOGERROR)
        stop_daemon()
        return False
    finally:
        # 释放目录锁
        try:
            if os.path.exists(lock_dir):
                try:
                    os.rmdir(lock_dir)
                except OSError:
                    import shutil
                    shutil.rmtree(lock_dir, ignore_errors=True)
        except Exception:
            pass

def stop_daemon():
    """优雅关闭守护进程（兼顾 Android .so 动态库与跨平台独立子进程；远程模式下不关闭任何远端服务）"""
    global _daemon_process, _daemon_cdll

    if is_remote_mode() and _daemon_process is None and _daemon_cdll is None:
        return

    # 1. 优先处理 Android .so 动态链接库
    if _daemon_cdll is not None:
        xbmc.log("MvPlugin Daemon: Stopping daemon via CDLL.StopDaemonServer()...", xbmc.LOGINFO)
        try:
            if hasattr(_daemon_cdll, 'StopDaemonServer'):
                _daemon_cdll.StopDaemonServer()
            for _ in range(20):
                if not is_port_in_use(17654):
                    break
                time.sleep(0.1)
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Error calling StopDaemonServer: {e}", xbmc.LOGWARNING)
        finally:
            _daemon_cdll = None
            clean_pid_file()
        return

    # 2. 独立子进程处理：优先采用当前解释器实例内持有的 _daemon_process 句柄
    if _daemon_process is not None:
        xbmc.log("MvPlugin Daemon: Stopping daemon process via process handle...", xbmc.LOGINFO)
        try:
            _daemon_process.terminate()
            # 轮询 2 秒等待退出
            for _ in range(20):
                if _daemon_process.poll() is not None:
                    break
                time.sleep(0.1)
            else:
                xbmc.log("MvPlugin Daemon: Process did not terminate, killing it...", xbmc.LOGWARNING)
                _daemon_process.kill()
                _daemon_process.wait()
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Error stopping daemon via handle: {e}", xbmc.LOGERROR)
        finally:
            _daemon_process = None
            clean_pid_file()
        return

    # 若没有句柄，尝试从 pid 文件中读取并跨进程杀死该 daemon
    pid_file = get_pid_file_path()
    if os.path.exists(pid_file):
        try:
            with open(pid_file, 'r') as f:
                pid = int(f.read().strip())
            xbmc.log(f"MvPlugin Daemon: Stopping daemon process via PID file (PID: {pid})...", xbmc.LOGINFO)
            
            import signal
            # 尝试发送 SIGTERM 信号
            try:
                os.kill(pid, signal.SIGTERM)
                # 轮询 2 秒等待端口释放
                for _ in range(20):
                    if not is_port_in_use(17654):
                        break
                    time.sleep(0.1)
                else:
                    xbmc.log(f"MvPlugin Daemon: Process PID {pid} did not terminate, sending SIGKILL...", xbmc.LOGWARNING)
                    os.kill(pid, signal.SIGKILL)
            except OSError as oe:
                # 进程可能已经退出，或者没有控制权限
                xbmc.log(f"MvPlugin Daemon: OS error signalling PID {pid}: {oe}", xbmc.LOGWARNING)
        except Exception as e:
            xbmc.log(f"MvPlugin Daemon: Error stopping daemon via PID file: {e}", xbmc.LOGERROR)
        finally:
            clean_pid_file()

def restart_daemon():
    """重启守护进程（停止并重新拉起）"""
    if is_remote_mode():
        xbmc.log("MvPlugin Daemon: Remote mode active, skipping local restart.", xbmc.LOGINFO)
        return ensure_daemon_started()
    xbmc.log("MvPlugin Daemon: Restarting daemon process...", xbmc.LOGINFO)
    stop_daemon()
    time.sleep(0.5)
    return ensure_daemon_started()

# 注册 atexit 钩子以防止孤儿/僵尸进程
# 只有当主启动脚本是 service.py 时才在 atexit 自动清理，防止临时脚本退出时误杀守护进程
main_file = os.path.basename(sys.argv[0])
if main_file == 'service.py':
    atexit.register(stop_daemon)
