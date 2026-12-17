# -*- coding: utf-8 -*-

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
"""
logincd2.py - CloudDrive2 115open 一键重新登录脚本 (Kodi RunScript)

用法: RunScript(special://skin/scripts/logincd2.py)

流程:
  0) 检测 CD2 登录态: 未登录 -> 弹二级选择窗口("登录 CloudDrive2 账户" /
     "升级/切换CloudDrive2版本"), 选择登录则显示指向盒子 Web 管理页
     (http://<IP>:19798)的二维码, 用户扫码在 Web 界面登录 CD2,
     脚本自动检测登录态后进入下一步; 选择升级则执行 cd2update.py;
     已登录 -> 直接进入下一步
  1) 弹出主选择对话框 ("115open 重新登录" / "升级/切换CloudDrive2版本" /
     "退出当前 CloudDrive2 账户"), 选择升级同样执行 cd2update.py
  2) 获取 API token (优先用 CD2 落盘的 token: 老版 device_token/token.db,
     新版 1.2.3 用 sqlite admin_tokens 表, 免账号密码)
  3) 删除已登录的 115open
  4) 调用 APILogin115OpenQRCode 流式接口取回授权二维码并在 Kodi 窗口显示
     (每次运行只申请一次二维码, 绝不自动刷新, 避免被 115 封 IP)
  5) 用户用 115 客户端扫码授权 -> 脚本轮询直到登录完成/失败
  6) 确认挂载点为 /storage/videos/CloudNAS/CloudDrive
  选择"退出当前 CloudDrive2 账户"时: 二次确认 -> Logout -> 清除本地凭据缓存

协议: CloudDrive2 内置 gRPC-Web (clouddrive.CloudDriveFileSrv, 端口 19798)。
登录态 token 来源(三来源合并, 逐个校验, 新老版本兼容):
  - 0.8.x  : device_token.txt / token.db 里的稳定 UUID
  - 1.2.3  : device_token.txt 变空、文件 token 会失效; 有效 token 在
             clouddrive_data.sqlite 的 admin_tokens 表, 每次登录动态生成
  gRPC 服务名/方法/鉴权(Bearer)/返回字段两版一致, 无需分版本处理。
本脚本 protobuf 编解码 / gRPC-Web 客户端 / PNG 生成均为纯 Python 实现;
sqlite 用内置模块, 不可用时回退设备 sqlite3 命令。
"""

import os
import re
import sys
import time
import json
import socket
import struct
import hashlib
import base64
import urllib.request
import urllib.error
import urllib.parse
import zlib

import xbmc
import xbmcgui
import xbmcvfs
import xbmcaddon

# ---------------------------------------------------------------------------
# 配置区
# ---------------------------------------------------------------------------
CD2_HOST        = "127.0.0.1"
CD2_PORT        = 19798
CD2_GRPC_PATH   = "/clouddrive.CloudDriveFileSrv/"
MOUNT_PATH      = "/storage/videos/CloudNAS/CloudDrive"

# CD2 服务端数据目录: device_token.txt 是稳定的设备 token, 可直接作为
# Bearer token 调用全部 RPC; GetAccountStatus(device_token) 能准确反映
# Web 账号登录态 (status=0 已登录 / status=13、16 未登录/token 无效)。
CD2_DATA_DIR      = "/storage/Waytech/CloudDrive2/"
CD2_DEVICE_TOKEN  = CD2_DATA_DIR + "device_token.txt"
# 重置系统后 device_token.txt 会变成 0 字节, 但 CD2 登录后会把会话 token
# (36 位 UUID) 写进 token.db, 实测该 UUID 可直接当 Bearer token 用。
# 版本兼容(关键, 均为 SSH 实测):
#   老版本 0.8.x  —— 有效 token 落盘在 token.db（稳定）
#   新版本 1.2.3  —— 改为「登录后动态生成 admin token」机制：
#                    · device_token.txt 变 0 字节
#                    · token.db / token.db.migrated 里是历史残留，登录后会失效
#                      （实测 GetAccountStatus 返回 status=16 Invalid auth token）
#                    · 真正有效的 token 写在 clouddrive_data.sqlite 的
#                      admin_tokens 表（每次登录生成新值）——实测用它调
#                      GetAccountStatus 返回 status=0 + 用户名，且可跑
#                      GetAllCloudApis / GetMountPoints。
# 因此 token 候选新增第三个来源 read_admin_tokens()（sqlite），三来源合并后
# 逐个用 GetAccountStatus 校验，失效的自动跳过、有效的自动采用。老版本没有
# 该表或表为空时自动跳过，继续用文件 token，新老版本全兼容。
CD2_TOKEN_DB          = CD2_DATA_DIR + "token.db"
CD2_TOKEN_DB_MIGRATED = CD2_DATA_DIR + "token.db.migrated"
CD2_DATA_SQLITE       = CD2_DATA_DIR + "clouddrive_data.sqlite"
WEB_LOGIN_TIMEOUT = 300  # Web 扫码登录窗口最长等待秒数 (仅轮询, 不申请任何二维码)
LANIP_CACHE       = "/storage/.kodi/temp/cd2_lan_ip.txt"  # 上次可用的 LAN IP (仅兜底)
# 115 扫码会话结束(收到 CLOSE 帧)后, 继续轮询账号列表的宽限秒数。
# 115open 写入 CD2 账号列表通常滞后于 CLOSE 几秒, 立刻判定失败会误报。
QR_CLOSE_GRACE = 90

# 可选网盘列表 (后续可在此增加其它网盘，接口需对应实现)
CLOUD_OPTIONS = [
    {"name": "115open", "label": "115open (115网盘开放平台)"},
]

# 目标插件 id：可能是 service.clouddrive2 / service.clouddrive 或其它含 clouddrive 的 id。
# 动态发现并优先取 service.clouddrive2；这里只用于定位凭据缓存目录，
# 不影响 gRPC 主流程（数据目录 /storage/Waytech/CloudDrive2/ 与 id 无关）。
def _discover_cd2_addon_id():
    default_id = "service.clouddrive2"
    ids = []
    # 1) JSON-RPC 枚举已安装插件
    try:
        payload = json.dumps({
            "jsonrpc": "2.0", "method": "Addons.GetAddons",
            "params": {"properties": ["name"]}, "id": 1,
        })
        data = json.loads(xbmc.executeJSONRPC(payload))
        for a in data.get("result", {}).get("addons", []) or []:
            aid = a.get("addonid", "") if isinstance(a, dict) else ""
            if aid and aid not in ids:
                ids.append(aid)
    except Exception:
        pass
    # 2) 扫描插件目录兜底
    home = ""
    try:
        home = xbmcvfs.translatePath("special://home/addons/")
        for name in os.listdir(home):
            full = os.path.join(home, name)
            if not os.path.isdir(full):
                continue
            aid = name
            try:
                with open(os.path.join(full, "addon.xml"), "r", errors="replace") as fh:
                    m = re.search(r'<addon\b[^>]*\bid\s*=\s*["\']([^"\']+)["\']', fh.read())
                    if m:
                        aid = m.group(1)
            except Exception:
                pass
            if aid and aid not in ids:
                ids.append(aid)
    except Exception:
        pass

    # 3) 用 bin/clouddrive + bin/wwwroot 过滤出真正需要更新的插件
    valid = []
    for aid in ids:
        if "clouddrive" not in aid.lower():
            continue
        try:
            d = os.path.join(home, aid) if home else ""
            if d and (os.path.isfile(os.path.join(d, "bin", "clouddrive"))
                      and os.path.isdir(os.path.join(d, "bin", "wwwroot"))):
                valid.append(aid)
        except Exception:
            pass
    if not valid:
        return default_id
    if default_id in valid:
        return default_id
    if "service.clouddrive" in valid:
        return "service.clouddrive"
    return sorted(valid)[0]


ADDON_ID = _discover_cd2_addon_id()
try:
    _ADDON = xbmcaddon.Addon(ADDON_ID)
    _USERDATA = xbmcvfs.translatePath(_ADDON.getAddonInfo("profile"))
except Exception:
    _USERDATA = "/storage/.kodi/userdata/addon_data/%s/" % ADDON_ID
if not _USERDATA.endswith("/"):
    _USERDATA += "/"
CRED_FILE = _USERDATA + "cd2_login_cred.json"

QR_TMP = "/storage/.kodi/temp/cd2_login_qr.png"

# Kodi 的 ControlImage 按路径缓存图片: 若二维码始终写到同一个文件,
# setImage(同一路径) 不会重新加载, 界面会一直显示第一次的旧(已过期)二维码。
# 因此每次生成二维码都用一个唯一文件名, 强制 Kodi 重新加载。
_QR_SEQ = [0]


def new_qr_path():
    """返回一个全新的二维码图片路径 (带时间戳+序号), 避免 Kodi 图片缓存。"""
    _QR_SEQ[0] += 1
    return "/storage/.kodi/temp/cd2_login_qr_%d_%d.png" % (
        int(time.time() * 1000), _QR_SEQ[0])


def clean_old_qr(keep=None):
    """清理旧的二维码临时图片, 只保留 keep 指定的那个。"""
    try:
        import glob
        for p in glob.glob("/storage/.kodi/temp/cd2_login_qr*.png"):
            if p != keep:
                try:
                    os.remove(p)
                except Exception:
                    pass
    except Exception:
        pass

# 115 扫码状态文本
_STATUS_TEXT = {
    0: "正在生成二维码…",
    1: "等待扫码：请用 115 客户端扫描屏幕上的二维码",
    2: "已扫码，请在手机上确认授权…",
    3: "授权成功，正在完成登录…",
    4: "二维码已失效，正在刷新…",
    5: "登录超时",
}


def log(msg, level=xbmc.LOGINFO):
    try:
        xbmc.log("[logincd2] " + str(msg), level)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 工具: 凭据本地缓存 (不明文落盘)
# ---------------------------------------------------------------------------
# 仅在 device_token 不可用、必须用账号密码换 JWT 的兜底路径才会写这个文件。
# 正常流程(Web 扫码登录)根本不保存密码。密钥优先由盒子独有的 device_token
# 派生, 因此即使整份皮肤被复制到别处, 单靠脚本里的常量也无法还原密码。
_CRED_KEY_FALLBACK = b"cd2-logincd2-v1"


def _xor_bytes(data, key):
    kb = key if isinstance(key, bytes) else key.encode("utf-8")
    return bytes(b ^ kb[i % len(kb)] for i, b in enumerate(data))


def _token_cred_key():
    """用盒子独有的 device_token 派生密钥; 取不到返回 b""。"""
    try:
        dt = read_device_token()
    except Exception:
        dt = ""
    if not dt:
        return b""
    return hashlib.sha256(("cd2-logincd2|" + dt).encode("utf-8")).hexdigest()[:32].encode("ascii")


def _obfuscate(plain, key):
    return base64.b64encode(_xor_bytes(plain.encode("utf-8"), key)).decode("ascii")


def _deobfuscate(enc, key):
    return _xor_bytes(base64.b64decode(enc.encode("ascii")), key).decode("utf-8")


def load_creds():
    """返回 (user, password) 或 (None, None)。"""
    try:
        if not xbmcvfs.exists(CRED_FILE):
            return None, None
        f = xbmcvfs.File(CRED_FILE, "r")
        data = f.read()
        f.close()
        obj = json.loads(data)
        # v=2: 用 device_token 派生密钥(设备相关); v=1/无字段: 旧版固定盐。
        # 严格按版本选密钥, 不做跨版本回退 —— 否则固定盐会把加固化掉。
        if int(obj.get("v", 1)) >= 2:
            key = _token_cred_key()
            if not key:
                log("load_creds: device_token 缺失, 缓存凭据无法解密", xbmc.LOGWARNING)
                return None, None
        else:
            key = _CRED_KEY_FALLBACK
        return _deobfuscate(obj["u"], key), _deobfuscate(obj["p"], key)
    except Exception as e:
        log("load_creds failed: %s" % e, xbmc.LOGWARNING)
        return None, None


def save_creds(user, pwd):
    try:
        d = os.path.dirname(CRED_FILE)
        if not xbmcvfs.exists(d):
            try:
                xbmcvfs.mkdirs(d)
            except Exception:
                pass
        # 有 device_token 时用派生密钥(v=2); 没有才退回固定盐(v=1)
        key = _token_cred_key()
        ver = 2 if key else 1
        if not key:
            key = _CRED_KEY_FALLBACK
        obj = {"v": ver, "u": _obfuscate(user, key), "p": _obfuscate(pwd, key)}
        f = xbmcvfs.File(CRED_FILE, "w")
        f.write(json.dumps(obj))
        f.close()
        try:
            os.chmod(CRED_FILE, 0o600)  # 仅属主可读写
        except Exception:
            pass
    except Exception as e:
        log("save_creds failed: %s" % e, xbmc.LOGWARNING)


def prompt_creds():
    """首次运行: 通过 Kodi 软键盘输入 Web 账号与密码。"""
    kb = xbmc.Keyboard("", "请输入 CloudDrive2 Web 管理账号 (邮箱)")
    kb.doModal()
    user = kb.getText() if kb.isConfirmed() else ""
    if not user:
        return None, None
    kb2 = xbmc.Keyboard("", "请输入 CloudDrive2 Web 管理密码", True)
    kb2.doModal()
    pwd = kb2.getText() if kb2.isConfirmed() else ""
    if not pwd:
        return None, None
    return user, pwd


# ---------------------------------------------------------------------------
# Protobuf wire 编解码 (纯 Python)
# ---------------------------------------------------------------------------
def pb_varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def pb_str(field, value):
    if isinstance(value, str):
        value = value.encode("utf-8")
    return pb_varint((field << 3) | 2) + pb_varint(len(value)) + value


def pb_bool(field, value):
    return pb_varint((field << 3) | 0) + pb_varint(1 if value else 0)


def pb_u32(field, value):
    return pb_varint((field << 3) | 0) + pb_varint(int(value))


def _read_varint(buf, i):
    n = 0
    shift = 0
    while i < len(buf):
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        shift += 7
        if not (b & 0x80):
            return n, i
    raise ValueError("varint overflow")


def pb_fields(buf):
    """解析消息, 返回 {field: value}；bytes 字段保留 bytes，重复字段聚合成 list。"""
    out = {}
    i = 0
    try:
        while i < len(buf):
            key, i = _read_varint(buf, i)
            fn, wt = key >> 3, key & 7
            if fn == 0:
                break
            if wt == 0:
                v, i = _read_varint(buf, i)
            elif wt == 2:
                ln, i = _read_varint(buf, i)
                v = buf[i:i + ln]
                i += ln
            elif wt == 5:
                v = buf[i:i + 4]
                i += 4
            elif wt == 1:
                v = buf[i:i + 8]
                i += 8
            else:
                break
            if fn in out:
                if not isinstance(out[fn], list):
                    out[fn] = [out[fn]]
                out[fn].append(v)
            else:
                out[fn] = v
    except Exception:
        pass
    return out


def mask_secret(s):
    """日志脱敏: 账号/ID 只留少量字符, 避免日志被分享时泄露账号。"""
    s = "" if s is None else str(s)
    if not s:
        return ""
    if "@" in s:
        name, _, domain = s.partition("@")
        keep = name[:2] if len(name) > 2 else name[:1]
        return "%s***@%s" % (keep, domain)
    if len(s) <= 3:
        return s[0] + "***"
    return s[:2] + "***" + s[-2:]


def pb_text(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v)


def _ip_candidates():
    """枚举本机可能的 LAN IPv4 地址 (去重, 排除 127.x)。"""
    found = []

    def add(ip):
        if ip and not ip.startswith("127.") and ip not in found:
            found.append(ip)

    # 1) 读默认路由网关 (Destination=00000000), 再用 UDP connect 取出口 IP。
    #    UDP connect 不实际发包, 只让内核选路由, 因此很快且无副作用。
    try:
        with open("/proc/net/route", "r") as f:
            for line in f.readlines()[1:]:
                p = line.split()
                if len(p) < 3 or p[1] != "00000000":
                    continue
                gw = socket.inet_ntoa(struct.pack("<L", int(p[2], 16)))
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    s.settimeout(0.5)
                    s.connect((gw, 80))
                    add(s.getsockname()[0])
                except Exception:
                    pass
                finally:
                    s.close()
    except Exception:
        pass

    # 2) 公网地址兜底 (同样是 UDP connect)
    for t in ("8.8.8.8", "223.5.5.5", "1.1.1.1"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.settimeout(0.5)
                s.connect((t, 80))
                add(s.getsockname()[0])
            finally:
                s.close()
        except Exception:
            pass

    # 3) 主机名解析
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            add(info[4][0])
    except Exception:
        pass

    # 4) 直接按网卡名取地址 (SIOCGIFADDR), 覆盖上面都失败的情况
    try:
        import fcntl
        for dev in ("eth0", "wlan0", "br0", "eno1", "enp0s3"):
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    ip = socket.inet_ntoa(fcntl.ioctl(
                        s.fileno(), 0x8915,
                        struct.pack("256s", dev[:15].encode()))[20:24])
                    add(ip)
                finally:
                    s.close()
            except Exception:
                pass
    except Exception:
        pass

    return found


def _tcp_open(ip, port, timeout=1.0):
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.settimeout(timeout)
            return s.connect_ex((ip, port)) == 0
        finally:
            s.close()
    except Exception:
        return False


def get_lan_ip():
    """运行时探测盒子 LAN IP (用于生成 Web 登录二维码)。

    每次运行都重新探测, 不缓存结果、不写死地址 —— 盒子换了 IP, 二维码内容会
    自动跟着变。候选地址里优先选 19798 端口真的能连上的那个, 保证二维码里的
    http://ip:19798 手机一定能打开。
    """
    cands = _ip_candidates()
    log("get_lan_ip candidates=%s" % (cands,))
    for ip in cands:
        if _tcp_open(ip, CD2_PORT):
            log("get_lan_ip chose %s (port %d reachable)" % (ip, CD2_PORT))
            try:
                with open(LANIP_CACHE, "w") as f:
                    f.write(ip)
            except Exception:
                pass
            return ip

    # 探测不到时退回"上次成功使用过的 IP", 比写死一个固定地址更可能正确
    try:
        with open(LANIP_CACHE, "r") as f:
            cached = f.read().strip()
        if cached and not cached.startswith("127."):
            log("get_lan_ip fallback to cached %s" % cached, xbmc.LOGWARNING)
            return cached
    except Exception:
        pass

    if cands:
        log("get_lan_ip fallback to first candidate %s" % cands[0],
            xbmc.LOGWARNING)
        return cands[0]

    log("get_lan_ip: no candidate found", xbmc.LOGERROR)
    return "127.0.0.1"


def read_device_token():
    """读取 CD2 落盘的设备 token (可直接作为 Bearer token)。失败返回 ""。"""
    try:
        if not os.path.exists(CD2_DEVICE_TOKEN):
            return ""
        with open(CD2_DEVICE_TOKEN, "r") as f:
            return f.read().strip()
    except Exception as e:
        log("read_device_token failed: %s" % e, xbmc.LOGWARNING)
        return ""


def _token_db_files():
    """列出所有可能的 token.db* 文件，按优先级去重。

    优先显式列出已知的两个（老版 token.db / 新版 token.db.migrated），
    再 glob 扫描 token.db* 兜底将来可能的其它改名（如 token.db.bak），
    保证老版本 0.8.x 与新版本 1.2.3 都能找到有效 token。
    """
    paths = []
    for p in (CD2_TOKEN_DB, CD2_TOKEN_DB_MIGRATED):
        if p not in paths:
            paths.append(p)
    try:
        import glob
        for p in sorted(glob.glob(CD2_DATA_DIR + "token.db*")):
            if p not in paths:
                paths.append(p)
    except Exception:
        pass
    return paths


def read_token_db_tokens():
    """从 CD2 的所有 token.db* 文件提取候选 token（device_token 为空时的来源）。

    实测: token 文件里 36 位 UUID 可直接作为 Bearer token 调 GetAccountStatus /
    GetAllCloudApis / Mount，与 device_token.txt 等价。老版本写在 token.db，
    新版本 1.2.3 迁移为 token.db.migrated。这里把所有 token.db* 文件里的
    UUID / JWT 形态串都提取出来，由调用方逐个校验其有效性。
    """
    out = []
    patterns = (
        rb"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
        rb"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",
    )
    for path in _token_db_files():
        try:
            if not os.path.exists(path):
                continue
            with open(path, "rb") as f:
                raw = f.read(256 * 1024)
        except Exception as e:
            log("read_token_db %s failed: %s" % (path, e), xbmc.LOGWARNING)
            continue
        for pat in patterns:
            for m in re.finditer(pat, raw):
                t = m.group(0).decode("ascii", "ignore")
                if t and t not in out:
                    out.append(t)
                    log("token candidate from %s: %s" % (os.path.basename(path), t[:8]))
    return out


def read_admin_tokens():
    """从 CD2 1.2.3 的 sqlite admin_tokens 表读取有效 token（新版本来源）。

    实测机制: 1.2.3 Web 扫码登录成功后，CD2 会生成一个新的 admin token
    写进 clouddrive_data.sqlite 的 admin_tokens 表（token, expires_at）。
    该文件 token.db* 里的旧 UUID 会同时失效。用这里的 token 调
    GetAccountStatus 返回 status=0 + 用户名，是新版登录态的真实来源。

    老版本 0.8.x 没有这张表或表为空，函数返回空列表，自动跳过；完全兼容。
    """
    out = []
    rows = []

    # 路径1: Python 内置 sqlite3（优先，只读模式避免与运行中的 CD2 争用锁库）
    try:
        import sqlite3
        con = sqlite3.connect(
            "file:%s?mode=ro" % CD2_DATA_SQLITE, uri=True, timeout=3
        )
        try:
            rows = [r[0] for r in con.execute("SELECT token FROM admin_tokens")]
        finally:
            con.close()
    except ImportError:
        log("sqlite3 模块不可用，改用命令行读取", xbmc.LOGWARNING)
    except Exception as e:
        log("sqlite3 读取失败，改用命令行：%s" % e, xbmc.LOGWARNING)

    # 路径2: 设备自带 sqlite3 命令（Kodi 内置 Python 未编译 sqlite3 时的兜底）
    if not rows:
        try:
            import subprocess
            p = subprocess.Popen(
                ["sqlite3", CD2_DATA_SQLITE, "SELECT token FROM admin_tokens;"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            text, _ = p.communicate(timeout=5)
            if p.returncode == 0 and text:
                rows = [line.strip() for line in
                        text.decode("utf-8", "replace").splitlines() if line.strip()]
        except Exception as e:
            log("sqlite3 命令行读取失败：%s" % e, xbmc.LOGWARNING)

    for value in rows:
        t = str(value).strip() if value else ""
        if t and t not in out:
            out.append(t)
            log("admin_token candidate: %s" % t[:8])
    return out


def token_candidates():
    """按优先级列出候选 (token, 来源)。

    三来源覆盖新老版本:
      1. device_token.txt        —— 老版本稳定设备 token
      2. token.db* 文件          —— 老版本会话 token（新版本为失效残留）
      3. sqlite admin_tokens 表  —— 新版本 1.2.3 登录后动态生成的有效 token
    调用方(current_login_state)会逐个用 GetAccountStatus 校验，失效的自动跳过。
    """
    seen = []
    cands = []
    dt = read_device_token()
    if dt:
        cands.append((dt, "device_token"))
        seen.append(dt)
    for t in read_token_db_tokens():
        if t not in seen:
            cands.append((t, "token.db"))
            seen.append(t)
    # 新版本 1.2.3: 从 sqlite admin_tokens 表读（优先级最高，放最前）
    for t in read_admin_tokens():
        if t not in seen:
            cands.insert(0, (t, "admin_tokens"))
            seen.insert(0, t)
    return cands


def web_login_state(device_token=None):
    """用给定 token 查询 Web 账号登录态 (不传则用 device_token.txt)。"""
    tok = device_token or read_device_token()
    if not tok:
        return False, ""
    grpc = GRPCWeb(token=tok)
    ok, f, status, msg = grpc.call("GetAccountStatus", b"")
    user_name = pb_text(f.get(1, "")) if f else ""
    logged_in = bool(ok and str(status) == "0" and user_name)
    return logged_in, user_name


def current_login_state():
    """解析当前登录态 + 可用 token, 全程不需要账号密码。

    返回 (logged_in, user_name, token, source); 未登录时 token 为空串。
    """
    for tok, src in token_candidates():
        ok, name = web_login_state(tok)
        log("current_login_state: %s -> ok=%s user=%s"
            % (src, ok, mask_secret(name)))
        if ok:
            return True, name, tok, src
    return False, "", "", ""


def get_api_token():
    """获取可用于后续 RPC 的 token。

    优先用 CD2 自己落盘的 token (device_token.txt / token.db), 这样 Web 扫码
    登录后无需账号密码; 两者都不可用时才回退到账号密码换 JWT。
    返回 (token, err)。
    """
    logged_in, name, tok, src = current_login_state()
    if logged_in and tok:
        log("get_api_token: using %s (user=%s)" % (src, mask_secret(name)))
        return tok, ""
    user, pwd = load_creds()
    if not user or not pwd:
        user, pwd = prompt_creds()
        if not user or not pwd:
            return None, "未输入 CloudDrive2 账号/密码"
    token, err = api_get_token(user, pwd)
    if token:
        save_creds(user, pwd)
    return token, err


# ---------------------------------------------------------------------------
# gRPC-Web 客户端 (urllib, 不走系统代理)
# ---------------------------------------------------------------------------
class GRPCWeb:
    def __init__(self, host=CD2_HOST, port=CD2_PORT, token=None, timeout=30):
        self.base = "http://%s:%d%s" % (host, port, CD2_GRPC_PATH)
        self.token = token
        self.timeout = timeout
        # 禁用环境代理 (CoreELEC 上 urllib 可能被 http_proxy 劫持导致 502)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _headers(self):
        h = {
            "content-type": "application/grpc-web+proto",
            "x-grpc-web": "1",
            "grpc-accept-encoding": "identity",
            "Accept": "application/grpc-web+proto",
        }
        if self.token:
            h["authorization"] = "Bearer " + self.token
        return h

    def call(self, method, payload=b"", timeout=None):
        """普通一元 RPC。返回 (ok, fields, grpc_status, grpc_message)。"""
        body = b"\x00" + struct.pack(">I", len(payload)) + payload
        req = urllib.request.Request(
            self.base + method, data=body, headers=self._headers(), method="POST")
        try:
            r = self.opener.open(req, timeout=timeout or self.timeout)
            raw = r.read()
            status = r.headers.get("grpc-status") or r.headers.get("grpc-status:0")
            msg = r.headers.get("grpc-message", "")
        except urllib.error.HTTPError as e:
            raw = e.read()
            status = e.headers.get("grpc-status", "2")
            msg = e.headers.get("grpc-message", "")
        except Exception as e:
            log("grpc call %s error: %s" % (method, e), xbmc.LOGERROR)
            return False, {}, "2", str(e)

        frames, trailer = [], {}
        i = 0
        while i + 5 <= len(raw):
            flag = raw[i]
            ln = struct.unpack(">I", raw[i + 1:i + 5])[0]
            data = raw[i + 5:i + 5 + ln]
            i += 5 + ln
            if flag & 0x80:  # trailer
                for line in data.decode("utf-8", "replace").split("\r\n"):
                    if ":" in line:
                        k, v = line.split(":", 1)
                        trailer[k.strip()] = v.strip()
                        if k.strip() == "grpc-status":
                            status = v.strip()
                        elif k.strip() == "grpc-message":
                            msg = v.strip()
            else:
                frames.append(data)
        f = pb_fields(frames[0]) if frames else {}
        ok = str(status) in ("0", "None", "") and bool(frames)
        return ok, f, status, urllib.parse.unquote(msg) if msg else ""

    def stream(self, method, payload=b"", on_frame=None, timeout=300, check_abort=None):
        """服务端流式 RPC。逐帧回调 on_frame(fields)。返回 (ok, frames_fields列表, status, msg)。"""
        body = b"\x00" + struct.pack(">I", len(payload)) + payload
        req = urllib.request.Request(
            self.base + method, data=body, headers=self._headers(), method="POST")
        collected = []
        status = None
        msg = ""
        try:
            r = self.opener.open(req, timeout=timeout)
            status = r.headers.get("grpc-status")
            msg = r.headers.get("grpc-message", "") or ""
            while True:
                if check_abort and check_abort():
                    break
                head = r.read(5)
                if len(head) < 5:
                    break
                flag = head[0]
                ln = struct.unpack(">I", head[1:5])[0]
                data = r.read(ln)
                if len(data) < ln:
                    break
                if flag & 0x80:
                    for line in data.decode("utf-8", "replace").split("\r\n"):
                        if ":" in line:
                            k, v = line.split(":", 1)
                            k = k.strip()
                            if k == "grpc-status":
                                status = v.strip()
                            elif k == "grpc-message":
                                msg = v.strip()
                    break
                else:
                    f = pb_fields(data)
                    collected.append(f)
                    if on_frame:
                        on_frame(f)
        except Exception as e:
            log("grpc stream %s error: %s" % (method, e), xbmc.LOGERROR)
            return False, collected, status or "2", str(e)
        ok = str(status) in ("0", "None", "")
        return ok, collected, status, urllib.parse.unquote(msg) if msg else ""


# ---------------------------------------------------------------------------
# 纯 Python PNG 生成 (由 QR 矩阵绘制)
# ---------------------------------------------------------------------------
def write_png(path, matrix, box=8, border=4):
    """把二维 bool 矩阵绘制成 PNG (灰度, 无外部依赖)。"""
    rows = len(matrix)
    cols = len(matrix[0]) if rows else 0
    width = (cols + 2 * border) * box
    height = (rows + 2 * border) * box

    raw = bytearray()
    blank = bytes([255] * (border * box))  # 左右静默区留白
    for by in range(border, rows + border):
        row = bytearray(blank)
        for bx in range(border, cols + border):
            dark = bool(matrix[by - border][bx - border])
            px = 0 if dark else 255
            row.extend([px] * box)
        row.extend(blank)
        for _ in range(box):
            raw.append(0)  # filter type 0
            raw.extend(row)

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 0, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")

    f = xbmcvfs.File(path, "w")
    f.write(png)
    f.close()


def write_rgba_png(path, pixels, width, height):
    """把 RGBA 像素数据写成 PNG (颜色类型 6, 8bit)。pixels: bytearray, 每行 = width*4 字节。"""
    raw = bytearray()
    for y in range(height):
        row_start = y * width * 4
        raw.append(0)  # filter type 0
        raw.extend(pixels[row_start:row_start + width * 4])

    def chunk(tag, data):
        return (struct.pack(">I", len(data)) + tag + data +
                struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF))

    png = b"\x89PNG\r\n\x1a\n"
    png += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
    png += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    png += chunk(b"IEND", b"")
    f = xbmcvfs.File(path, "w")
    f.write(png)
    f.close()


def make_dialog_bg(path, width=1920, height=1080, border=16,
                   color=(0x28, 0x2A, 0x2E), alpha=0xEF):
    """生成一张等价皮肤 <texture border="16" colordiffuse="$VAR[transselect2]">
    common/dialog.png</texture> 的深色半透明圆角面板 PNG。

    Kodi 九宫格纹理: 四角圆角半径≈border, 中间纯色填充; colordiffuse 只改颜色不改
    alpha, 故面板为 alpha=EF 的深灰 (RGB 28/2A/2E)。这里直接用纯色圆角矩形渲染,
    避免依赖皮肤 XBT 纹理包和 $VAR 变量 (Python 侧无法解析)。
    """
    r, g, b, a = color[0], color[1], color[2], alpha
    rad = border
    solid = bytes((r, g, b, a))
    transparent = bytes((0, 0, 0, 0))
    px = bytearray()
    for y in range(height):
        # 计算该行因圆角产生的左右内缩
        inset = 0
        if y < rad:
            dy = rad - y
            inset = rad - int((rad * rad - dy * dy) ** 0.5)
        elif y >= height - rad:
            dy = y - (height - rad - 1)
            inset = rad - int((rad * rad - dy * dy) ** 0.5)
        row = transparent * inset + solid * (max(0, width - 2 * inset)) + transparent * inset
        px.extend(row[:width * 4])
    write_rgba_png(path, px, width, height)


def make_qr_png(text, out_path):
    """用随脚本同目录的 qrcode/ 纯 Python 包生成二维码 PNG。

    注意: 本脚本**不会**联网下载该模块(盒子可能无外网, 也避免引入外部依赖)。
    qrcode/ 目录必须随皮肤一起预装, 缺失时抛出可读的提示给上层弹窗。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    sys.path.insert(0, here)
    try:
        import qrcode
    except ImportError:
        raise RuntimeError(
            "缺少二维码模块：请把 qrcode/ 目录放到脚本同目录（%s/qrcode）后再运行"
            % here)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=8,
        border=4,
    )
    qr.add_data(text)
    qr.make(fit=True)
    matrix = qr.get_matrix()
    write_png(out_path, matrix, box=8, border=4)


# ---------------------------------------------------------------------------
# 业务接口封装
# ---------------------------------------------------------------------------
def api_login(user, pwd, sync_to_cloud=True):
    """调用 Login 恢复 Web 账号登录态 (退出账户后 clouddriveconf.json 被删,
    GetToken 会报 'CloudFS not login', 必须先 Login)。"""
    grpc = GRPCWeb()
    payload = (pb_str(1, user) + pb_str(2, pwd) +
               pb_bool(3, sync_to_cloud))
    ok, f, status, msg = grpc.call("Login", payload, timeout=40)
    err = pb_text(f.get(2, "")) if f else ""
    # 成功有两种返回: field1=true; 或账号本就登录时 field2="already login"
    # (此时没有 field1, 老判据会误判失败)。同账号密码能换到 JWT 也算登录成功。
    if ok and (f.get(1) or "already login" in (err or "").lower()):
        return True, ""
    if ok:
        # 直接走底层 GetToken 验证, 不能调用 api_get_token() —— 后者在
        # "not login" 时又会回头调用 api_login(), 形成递归。
        gt = GRPCWeb()
        gok, gf, gstatus, gmsg = gt.call(
            "GetToken", pb_str(1, user) + pb_str(2, pwd))
        if gok and gf.get(1) and pb_text(gf.get(3, "")):
            return True, ""
    return False, (err or msg or "Login 失败 (grpc-status=%s)" % status)


def api_get_token(user, pwd):
    grpc = GRPCWeb()
    payload = pb_str(1, user) + pb_str(2, pwd)
    ok, f, status, msg = grpc.call("GetToken", payload)
    if ok and f.get(1):
        token = pb_text(f.get(3, ""))
        if token:
            return token, ""
    err = msg or (pb_text(f.get(2, "")) if f else "")
    # 退出账户后本地登录态丢失 -> 自动重新 Login 再取 token
    low = (err or "").lower()
    if "not login" in low or "cloudfs" in low or str(status) == "13":
        log("GetToken 提示未登录, 尝试 Login 恢复登录态: %s" % err,
            xbmc.LOGWARNING)
        lok, lerr = api_login(user, pwd, sync_to_cloud=True)
        if lok:
            ok, f, status, msg = grpc.call("GetToken", payload)
            if ok and f.get(1):
                token = pb_text(f.get(3, ""))
                if token:
                    log("Login 恢复后 GetToken 成功")
                    return token, ""
        return None, ("Web 账号登录态恢复失败：%s" % lerr if not lok
                      else "重新登录后仍无法获取 token")
    return None, (err or "账号或密码错误 (grpc-status=%s)" % status)


def api_get_all_apis(token):
    grpc = GRPCWeb(token=token)
    ok, f, status, msg = grpc.call("GetAllCloudApis", b"")
    if not ok:
        return None, msg
    # CloudAPIList.apis (field 1, repeated message)
    apis_raw = f.get(1, [])
    if not isinstance(apis_raw, list):
        apis_raw = [apis_raw]
    apis = []
    for raw in apis_raw:
        if isinstance(raw, bytes):
            af = pb_fields(raw)
            apis.append({
                "name": pb_text(af.get(1, "")),
                "userName": pb_text(af.get(2, "")),
                "nickName": pb_text(af.get(3, "")),
            })
    return apis, ""


def api_remove_cloud(token, cloud_name, user_name):
    grpc = GRPCWeb(token=token)
    payload = (pb_str(1, cloud_name) + pb_str(2, user_name) +
               pb_bool(3, True))
    ok, f, status, msg = grpc.call("RemoveCloudAPI", payload)
    # FileOperationResult: field1 success(bool), field2 errorMessage(string)
    if ok and f.get(1):
        return True, ""
    err = pb_text(f.get(2, "")) if f else ""
    return False, (err or msg or "删除失败 (grpc-status=%s)" % status)


def api_logout(token, logout_from_cloudfs=True):
    """退出当前 CloudDrive2 Web 账户。

    Logout(UserLogoutRequest) -> FileOperationResult
      UserLogoutRequest:  field1 logoutFromCloudFS(bool)
      FileOperationResult: field1 success(bool), field2 errorMessage(string)
    Logout 需要 JWT (Bearer token)，故必须先取到 token 再调用。
    """
    grpc = GRPCWeb(token=token)
    payload = pb_bool(1, logout_from_cloudfs)
    ok, f, status, msg = grpc.call("Logout", payload, timeout=40)
    if ok and f.get(1):
        return True, ""
    err = pb_text(f.get(2, "")) if f else ""
    return False, (err or msg or "Logout 失败 (grpc-status=%s)" % status)


def api_get_mount_points(token):
    grpc = GRPCWeb(token=token)
    ok, f, status, msg = grpc.call("GetMountPoints", b"")
    if not ok:
        return None, msg
    raws = f.get(1, [])
    if not isinstance(raws, list):
        raws = [raws]
    mps = []
    for raw in raws:
        if isinstance(raw, bytes):
            mf = pb_fields(raw)
            mps.append({
                "mountPoint": pb_text(mf.get(1, "")),
                "sourceDir": pb_text(mf.get(2, "")),
                "isMounted": bool(mf.get(9, 0)),
                "failReason": pb_text(mf.get(10, "")),
            })
    return mps, ""


def api_unmount(token, path):
    """调用 Unmount 卸载挂载点 (MountPointRequest.field1=路径)。"""
    grpc = GRPCWeb(token=token)
    ok, f, status, msg = grpc.call("Unmount", pb_str(1, path))
    if ok and f.get(1):
        return True, ""
    err = pb_text(f.get(2, "")) if f else ""
    return False, (err or msg or "Unmount 失败 (grpc-status=%s)" % status)


def api_mount(token, path):
    """调用 Mount 用当前(新)网盘凭据重建 FUSE 挂载。"""
    grpc = GRPCWeb(token=token)
    ok, f, status, msg = grpc.call("Mount", pb_str(1, path))
    if ok and f.get(1):
        return True, ""
    err = pb_text(f.get(2, "")) if f else ""
    err = err or msg or ""
    # AddMountPoint(auto_mount=true) 后 CD2 可能已自动挂载, 此时 Mount 返回
    # "already mounted"。这代表挂载已生效, 应视为成功而不是失败。
    if "already mounted" in err.lower():
        return True, ""
    return False, (err or "Mount 失败 (grpc-status=%s)" % status)


def api_add_mount_point(token, path):
    """当挂载点配置丢失 (退出账户会清空 config.toml 的 [[mount_points]])
    时, 用原始参数重建挂载点配置。MountOption:
      1 mountPoint, 2 sourceDir, 3 localMount, 4 readOnly, 5 autoMount,
      6 uid, 7 gid, 8 permissions, 9 name
    """
    grpc = GRPCWeb(token=token)
    opt = (pb_str(1, path) +
           pb_str(2, "/") +
           pb_bool(3, False) +       # localMount
           pb_bool(4, False) +       # readOnly
           pb_bool(5, True) +        # autoMount
           pb_u32(6, 0) + pb_u32(7, 0) +
           pb_str(8, "0755") +
           pb_str(9, "CloudDrive"))
    ok, f, status, msg = grpc.call("AddMountPoint", opt, timeout=20)
    if ok and f.get(1):
        return True, ""
    err = pb_text(f.get(2, "")) if f else ""
    return False, (err or msg or "AddMountPoint 失败 (grpc-status=%s)" % status)


def api_remount(token, path):
    """确保挂载点存在并重建 FUSE 连接。

    场景1: token 失效掉盘后 FUSE 通道变 stale (Transport endpoint is not
           connected) —— 需显式 Unmount + Mount。
    场景2: 退出 cd2 账户后挂载点配置和目录都被清空 —— 需先建目录,
           再 AddMountPoint 重建配置, 否则 FUSE 无处可挂。
    """
    # 0) 关键: 先确保挂载目录存在。CD2 退出账户时会连同 config.toml 的
    #    [[mount_points]] 一起删除挂载点目录; FUSE 无法挂载到不存在的路径,
    #    Mount 会失败/静默不生效。此前"没有自动挂载"正是漏了这一步。
    try:
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)
            log("created mount dir: %s" % path)
    except Exception as e:
        log("create mount dir failed: %s" % e, xbmc.LOGERROR)
        return False, "创建挂载目录失败：%s" % e

    # 1) 确保挂载点配置仍在 (GetMountPoints 里查路径)
    mps, merr = api_get_mount_points(token)
    has_mp = bool(mps) and any(
        (mp.get("mountPoint", "").rstrip("/") == path.rstrip("/")) for mp in mps)
    if not has_mp:
        log("挂载点配置缺失, 调用 AddMountPoint 重建: %s" % merr)
        aok, aerr = api_add_mount_point(token, path)
        log("AddMountPoint result=%s err=%s" % (aok, aerr))
        if not aok:
            return False, "重建挂载点失败：%s" % aerr
        time.sleep(2)
        # AddMountPoint 自带 auto_mount, CD2 通常已自动挂上; 若目录已可访问,
        # 就不必再 Unmount+Mount, 避免多余的短暂中断。
        ready, _ = mount_is_accessible(path)
        if ready:
            log("AddMountPoint 后已自动挂载, 跳过 Unmount/Mount")
            return True, ""

    uok, uerr = api_unmount(token, path)
    log("unmount result=%s err=%s" % (uok, uerr))
    time.sleep(1)
    mok, merr = api_mount(token, path)
    log("mount result=%s err=%s" % (mok, merr))
    if not mok:
        # 若因“未卸载”导致挂载失败, 再重试一次
        time.sleep(1)
        mok, merr = api_mount(token, path)
        log("mount retry result=%s err=%s" % (mok, merr))
    return mok, (merr or ("卸载失败：%s" % uerr if not uok else ""))


def mount_is_accessible(path):
    """实际探测挂载点是否可访问 (而不只是读 API 的配置状态)。"""
    try:
        names = os.listdir(path)
        return True, names
    except OSError as e:
        return False, str(e)


# QRCodeScanMessageType: 0 SHOW_IMAGE, 1 SHOW_IMAGE_CONTENT,
#                        2 CHANGE_STATUS, 3 CLOSE, 4 ERROR
TYPE_SHOW_IMAGE        = 0
TYPE_SHOW_IMAGE_CONTENT = 1
TYPE_CHANGE_STATUS     = 2
TYPE_CLOSE             = 3
TYPE_ERROR             = 4


# ---------------------------------------------------------------------------
# Kodi 二维码显示窗口
# ---------------------------------------------------------------------------
class QRWindow(xbmcgui.WindowDialog):
    def __init__(self, title="115open 登录授权"):
        super(QRWindow, self).__init__()
        self.aborted = False
        self.title = title
        w = self.getWidth()
        h = self.getHeight()
        # 二维码尺寸 + 底部文字位置全部按比例算, 保证提示文字不会被屏幕下边缘裁掉
        self.img_size = min(int(h * 0.55), int(w * 0.45), 740)
        qr_top = int(h * 0.150)
        status_top = qr_top + self.img_size + int(h * 0.030)
        hint_top = status_top + int(h * 0.085)

        # 深色半透明圆角背景面板 (等价皮肤 common/dialog.png + transselect2)。
        # 按用户要求生成 1920x1080, 居中放置; 作为第一个控件添加, 处于最底层。
        self.bg_path = "/storage/.kodi/temp/cd2_login_bg.png"
        try:
            make_dialog_bg(self.bg_path, width=1920, height=1080,
                           border=16, color=(0x28, 0x2A, 0x2E), alpha=0xEF)
        except Exception as e:
            log("make_dialog_bg failed: %s" % e, xbmc.LOGWARNING)
            self.bg_path = ""
        self.bg = xbmcgui.ControlImage(
            (w - 1920) // 2, (h - 1080) // 2, 1920, 1080,
            self.bg_path, aspectRatio=0)

        self.img = xbmcgui.ControlImage(
            (w - self.img_size) // 2,
            qr_top,
            self.img_size, self.img_size,
            "", aspectRatio=0)
        self.qr_path = None
        # 关键: 所有控件必须在 __init__ 里创建并 addControl 到窗口,
        # 否则窗口虽能 show/接收按键(按返回会触发 "已取消"), 但里面一片空白,
        # 二维码图片与文字都看不到 —— 表现为 "二维码隐形"。
        self.lbl_title = xbmcgui.ControlLabel(
            int(w * 0.1), int(h * 0.050), int(w * 0.8), 60,
            self.title, alignment=2, font="font30")
        self.lbl_status = xbmcgui.ControlLabel(
            int(w * 0.1), status_top, int(w * 0.8), int(h * 0.075),
            "正在准备二维码…", alignment=2, font="font24")
        self.lbl_hint = xbmcgui.ControlLabel(
            int(w * 0.1), hint_top, int(w * 0.8), int(h * 0.06),
            "二维码过期请按返回键重新运行；按 返回/ESC 取消", alignment=2, font="font20")
        self.addControl(self.bg)
        self.addControl(self.img)
        self.addControl(self.lbl_title)
        self.addControl(self.lbl_status)
        self.addControl(self.lbl_hint)

    def show_qr_content(self, text):
        """把二维码文本渲染到全新文件并显示, 规避 Kodi 图片缓存。"""
        path = new_qr_path()
        make_qr_png(text, path)
        self.qr_path = path
        # 先清空再设置, 进一步确保 Kodi 重新加载图片
        try:
            self.img.setImage("")
        except Exception:
            pass
        self.img.setImage(path)
        clean_old_qr(keep=path)
        log("QR shown: %s (len=%d)" % (text[:60], len(text)))
        return path

    def show_qr_image(self, raw_or_url):
        """显示服务端给的二维码图片(URL 或 base64), 同样用唯一路径规避缓存。"""
        path = new_qr_path()
        f = xbmcvfs.File(path, "w")
        f.write(raw_or_url)
        f.close()
        self.qr_path = path
        try:
            self.img.setImage("")
        except Exception:
            pass
        self.img.setImage(path)
        clean_old_qr(keep=path)
        return path

    def set_status(self, text):
        try:
            self.lbl_status.setLabel(text)
        except Exception:
            pass

    def onAction(self, action):
        a = action.getId()
        if a in (xbmcgui.ACTION_NAV_BACK, xbmcgui.ACTION_PREVIOUS_MENU,
                 xbmcgui.ACTION_STOP):
            self.aborted = True


class WebLoginWindow(xbmcgui.WindowDialog):
    """显示"盒子 Web 管理页"二维码, 引导用户用手机扫码登录 CD2 Web 账户。

    与 115 授权窗口分开: 这里的二维码内容是 http://<盒子IP>:19798,
    由本脚本本地生成, 与 115 的二维码申请完全无关 (不会触发 115 风控)。
    """

    def __init__(self, url):
        super(WebLoginWindow, self).__init__()
        self.aborted = False
        w = self.getWidth()
        h = self.getHeight()
        # 二维码按高度自适应, 并留出底部文字空间: 之前固定 0.55h 的二维码
        # 把提示文字挤到 0.92h 处, 最后一行被屏幕下边缘裁掉了。
        self.img_size = min(int(h * 0.50), int(w * 0.40), 660)
        qr_top = int(h * 0.150)
        status_top = qr_top + self.img_size + int(h * 0.030)
        hint_top = status_top + int(h * 0.075)

        # 与 115 窗口一致的深色半透明圆角背景
        self.bg_path = "/storage/.kodi/temp/cd2_login_bg.png"
        try:
            make_dialog_bg(self.bg_path, width=1920, height=1080,
                           border=16, color=(0x28, 0x2A, 0x2E), alpha=0xEF)
        except Exception as e:
            log("make_dialog_bg failed: %s" % e, xbmc.LOGWARNING)
            self.bg_path = ""
        self.bg = xbmcgui.ControlImage(
            (w - 1920) // 2, (h - 1080) // 2, 1920, 1080,
            self.bg_path, aspectRatio=0)

        self.img = xbmcgui.ControlImage(
            (w - self.img_size) // 2, qr_top,
            self.img_size, self.img_size, "", aspectRatio=0)

        self.lbl_title = xbmcgui.ControlLabel(
            int(w * 0.06), int(h * 0.045), int(w * 0.88), 60,
            "扫码登录 CloudDrive2 账户", alignment=2, font="font30")
        self.lbl_url = xbmcgui.ControlLabel(
            int(w * 0.06), int(h * 0.105), int(w * 0.88), 40,
            url, alignment=2, font="font20")
        self.lbl_status = xbmcgui.ControlLabel(
            int(w * 0.06), status_top, int(w * 0.88), int(h * 0.06),
            "正在生成二维码…", alignment=2, font="font24")
        self.lbl_hint = xbmcgui.ControlLabel(
            int(w * 0.06), hint_top, int(w * 0.88), int(h * 0.13),
            "用手机浏览器/相机扫码，在打开的页面登录 CloudDrive2 账户。\n"
            "登录成功后本窗口自动进入下一步；按 返回/ESC 取消。\n"
            "若页面打不开，说明盒子 IP 有变，请按上方网址核对后再扫码。",
            alignment=2, font="font18")

        # 所有控件必须在 __init__ 内 addControl, 否则窗口空白(二维码"隐形")
        self.addControl(self.bg)
        self.addControl(self.img)
        self.addControl(self.lbl_title)
        self.addControl(self.lbl_url)
        self.addControl(self.lbl_status)
        self.addControl(self.lbl_hint)

        # 生成本地二维码 (全新唯一路径, 规避 Kodi 图片缓存)
        self.qr_error = ""
        self.qr_path = ""
        try:
            path = new_qr_path()
            make_qr_png(url, path)
            self.qr_path = path
            self.img.setImage(path)
            clean_old_qr(keep=path)
        except Exception as e:
            self.qr_error = str(e)
            log("WebLoginWindow make qr failed: %s" % e, xbmc.LOGERROR)

    def set_status(self, text):
        try:
            self.lbl_status.setLabel(text)
        except Exception:
            pass

    def onAction(self, action):
        a = action.getId()
        if a in (xbmcgui.ACTION_NAV_BACK, xbmcgui.ACTION_PREVIOUS_MENU,
                 xbmcgui.ACTION_STOP):
            self.aborted = True


def do_web_login_qr():
    """弹二维码引导用户在手机 Web 界面登录 CD2, 自动检测登录完成。

    二维码内容 = http://<盒子LAN IP>:19798 , 由本脚本本地生成, 不申请任何
    115 二维码。登录检测靠轮询 GetAccountStatus(device_token)。
    返回 True = 已登录; False = 用户取消/超时。
    """
    ip = get_lan_ip()
    url = "http://%s:%d" % (ip, CD2_PORT)
    log("do_web_login_qr: url=%s" % url)
    win = WebLoginWindow(url)
    if win.qr_error:
        # 没有 qrcode 模块时明确告知, 而不是留一个空白窗口
        err_qr = win.qr_error
        win.close()
        del win
        xbmcgui.Dialog().ok("logincd2", "无法生成登录二维码：%s" % err_qr)
        return False
    win.set_status("等待扫码：请用手机扫描二维码登录 CloudDrive2")
    win.show()

    logged_in = False
    user_name = ""
    start = time.time()
    last_status = None
    while not win.aborted:
        status_text = "等待扫码：请用手机扫描二维码登录 CloudDrive2"
        # 多来源轮询: device_token.txt / token.db —— 重置后 device_token 为空,
        # 只认它会永远检测不到登录(旧版就在此空转到 5 分钟超时)。
        ok, name, _tok, src = current_login_state()
        if ok:
            logged_in = True
            user_name = name
            status_text = "登录成功：%s（正在进入…）" % (name or "已登录")
            log("do_web_login_qr: login detected via %s" % src)
        if status_text != last_status:
            win.set_status(status_text)
            last_status = status_text
        if logged_in:
            break
        xbmc.sleep(700)
        if time.time() - start > WEB_LOGIN_TIMEOUT:
            log("do_web_login_qr: timeout")
            break

    user_aborted = win.aborted
    win.close()
    del win

    if logged_in:
        log("do_web_login_qr: success user=%s" % mask_secret(user_name))
        try:
            xbmcgui.Dialog().notification(
                "logincd2", "CloudDrive2 已登录：%s" % (user_name or "账户"),
                xbmcgui.NOTIFICATION_INFO, 2500)
        except Exception:
            pass
        return True

    if user_aborted:
        log("do_web_login_qr: cancelled by user")
    return False


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
# 特殊选项: 退出当前 CloudDrive2 账户 (不是网盘, 用 name 区分)
LOGOUT_OPTION = {"name": "__logout_cd2__", "label": "退出当前 CloudDrive2 账户"}
# 特殊选项: 升级/切换 CloudDrive2 版本 (调用独立的 cd2update.py)
UPDATE_OPTION = {
    "name": "__update_cd2__",
    "label": "升级/切换CloudDrive2版本",
}
CD2_UPDATE_COMMAND = "RunScript(special://skin/scripts/cd2update.py)"


def choose_cloud():
    extra = [UPDATE_OPTION, LOGOUT_OPTION]
    labels = [o["label"] for o in CLOUD_OPTIONS] + [o["label"] for o in extra]
    options = list(CLOUD_OPTIONS) + extra
    # 始终弹出选择框 (符合需求: 先弹出想要登录的网盘 / 退出账户)
    idx = xbmcgui.Dialog().select("请选择操作", labels)
    if idx < 0:
        return None
    return options[idx]


def confirm_mount(token):
    """确认挂载点为指定路径；若接口异常给出提示但不阻断登录结果。"""
    mps, err = api_get_mount_points(token)
    if mps is None:
        log("GetMountPoints failed: %s" % err, xbmc.LOGWARNING)
        return None, err
    for mp in mps:
        if mp.get("mountPoint", "").rstrip("/") == MOUNT_PATH.rstrip("/"):
            return mp, ""
    return None, "未在 CloudDrive2 中找到挂载点 %s" % MOUNT_PATH


def is_cd2_logged_in():
    """判断 CD2 Web 账户是否已登录 (无副作用, 绝不申请 115 二维码)。

    首选: CD2 自己落盘的 token (device_token.txt, 或重置后为空的 token.db)
    调 GetAccountStatus —— 准确且无需账号密码。都没有时才回退缓存凭据。
    返回 (logged_in, user_name)。
    """
    # 1) 落盘 token (Web 登录态的真实来源)
    if token_candidates():
        web_ok, web_user, _tok, src = current_login_state()
        log("is_cd2_logged_in: %s -> ok=%s user=%s"
            % (src or "no valid token", web_ok, mask_secret(web_user)))
        if web_ok:
            return True, web_user
        # token 明确报告未登录 (status=13/16) -> 直接判定未登录,
        # 不走凭据回退, 避免 api_get_token 的自动 Login 把状态"洗"成已登录。
        return False, ""

    # 2) 回退: 缓存账号密码换取 JWT (没有任何落盘 token 的机器)
    user, pwd = load_creds()
    if not user or not pwd:
        log("is_cd2_logged_in: no token, no cached creds -> not logged in")
        return False, ""
    token, err = api_get_token(user, pwd)
    if not token:
        log("is_cd2_logged_in: GetToken failed: %s" % err, xbmc.LOGWARNING)
        return False, ""
    grpc = GRPCWeb(token=token)
    ok, f, status, msg = grpc.call("GetAccountStatus", b"")
    user_name = pb_text(f.get(1, "")) if f else ""
    logged_in = bool(ok and str(status) == "0" and user_name)
    log("is_cd2_logged_in: creds -> ok=%s status=%s user=%s"
        % (ok, status, mask_secret(user_name)))
    return logged_in, user_name


def do_login_cd2():
    """CD2 未登录时: 弹单一项窗口 -> 显示 Web 登录二维码 -> 自动检测登录。

    用户点击"登录 CloudDrive2 账户"后, 弹出指向盒子 Web 管理页
    (http://<盒子IP>:19798) 的二维码, 用户用手机扫码在 Web 界面登录 CD2,
    脚本轮询 device_token 登录态自动进入下一步。无需在盒子上输入密码。
    """
    log("do_login_cd2 start")
    # 二级选择窗口: 登录 CloudDrive2 账户 / 升级切换版本
    idx = xbmcgui.Dialog().select(
        "CloudDrive2 未登录",
        ["登录 CloudDrive2 账户", UPDATE_OPTION["label"]])
    if idx < 0:
        log("do_login_cd2: user cancelled")
        return False
    if idx == 1:
        log("do_login_cd2: user chose update/switch cldrive2 version")
        xbmc.executebuiltin(CD2_UPDATE_COMMAND)
        return False

    ok = do_web_login_qr()
    if ok:
        log("do_login_cd2 success (web QR login)")
    return ok


def do_logout():
    """退出当前 CloudDrive2 Web 账户 (含 CloudFS 登录态)。"""
    log("do_logout start")
    if not xbmcgui.Dialog().yesno(
            "logincd2",
            "确定要退出当前 CloudDrive2 账户吗？\n"
            "退出后将清除 Web 登录态和本地保存的账号密码。"):
        log("do_logout cancelled by user")
        return

    token, err = get_api_token()
    if not token:
        xbmcgui.Dialog().ok("logincd2", "退出前获取登录凭证失败：%s" % err)
        return

    ok, e = api_logout(token, logout_from_cloudfs=True)
    if not ok:
        xbmcgui.Dialog().ok("logincd2", "退出 CloudDrive2 账户失败：%s" % e)
        log("do_logout failed: %s" % e, xbmc.LOGWARNING)
        return

    # 退出成功: 清除本地混淆缓存的账号密码, 下次运行需重新输入
    try:
        if xbmcvfs.exists(CRED_FILE):
            xbmcvfs.delete(CRED_FILE)
            log("cred cache removed after logout")
    except Exception as ex:
        log("remove cred cache failed: %s" % ex, xbmc.LOGWARNING)
    log("do_logout success")
    xbmcgui.Dialog().ok("logincd2", "已退出当前 CloudDrive2 账户。")


def main():
    log("logincd2 start")

    # 0) 检测 CD2 登录态: 未登录先弹单一项"登录 CloudDrive2 账户"窗口完成登录,
    #    登录成功后再进入主选择窗口。已登录则直接进入主选择窗口。
    logged_in, logged_user = is_cd2_logged_in()
    log("cd2 logged_in=%s user=%s" % (logged_in, mask_secret(logged_user)))
    if not logged_in:
        if not do_login_cd2():
            log("cd2 login not completed, abort")
            return
        # 登录后再复核一次登录态
        logged_in, logged_user = is_cd2_logged_in()
        log("after login: cd2 logged_in=%s user=%s" % (logged_in, mask_secret(logged_user)))
        if not logged_in:
            xbmcgui.Dialog().ok(
                "logincd2", "CloudDrive2 登录未生效，请用 Web 界面确认后重试。")
            return

    # 1) 选择网盘 (主选择窗口)
    cloud = choose_cloud()
    if not cloud:
        log("user cancelled cloud selection")
        return
    cloud_name = cloud["name"]
    if cloud_name == UPDATE_OPTION["name"]:
        log("user chose update/switch cldrive2 version")
        xbmc.executebuiltin(CD2_UPDATE_COMMAND)
        return
    if cloud_name == LOGOUT_OPTION["name"]:
        do_logout()
        return
    if cloud_name != "115open":
        xbmcgui.Dialog().ok("logincd2", "网盘 %s 的登录流程尚未实现" % cloud_name)
        return

    # 2) 获取 JWT (优先用 device_token, Web 扫码登录后无需密码)
    token, err = get_api_token()
    if not token:
        xbmcgui.Dialog().ok("logincd2", "登录 CloudDrive2 失败：%s" % err)
        return

    # 3) 删除已登录的 115open
    apis, err = api_get_all_apis(token)
    if apis is None:
        xbmcgui.Dialog().ok("logincd2", "获取当前云存储列表失败：%s" % err)
        return
    removed = 0
    for api in apis:
        if api.get("name", "").lower() == "115open":
            ok, e = api_remove_cloud(token, "115open", api.get("userName", ""))
            if ok:
                removed += 1
                log("removed 115open account user=%s" % mask_secret(api.get("userName", "")))
            else:
                log("remove 115open failed: %s" % e, xbmc.LOGWARNING)
    if removed == 0:
        log("no existing 115open account removed (may be none logged in)")

    # 等待删除生效
    xbmc.sleep(800)

    # 4) 弹出二维码窗口并启动扫码
    win = QRWindow()
    win.show()
    state = {"qr_shown": False, "error": "", "done": False,
             "close_reason": "", "status": "正在生成二维码…",
             "stream_closed": False}
    user_name_for_log = api.get("userName", "") if apis else ""

    def on_frame(f):
        try:
            mt = int(f.get(1, -1))
            message = pb_text(f.get(2, ""))
        except Exception:
            return
        log("QR frame type=%s msg=%r" % (mt, message[:120]))
        if mt == TYPE_SHOW_IMAGE_CONTENT:
            # message 是二维码内容文本
            if message:
                try:
                    win.show_qr_content(message)
                    state["qr_shown"] = True
                    state["status"] = "请用 115 客户端扫码并在手机上确认授权…"
                except Exception as e:
                    log("make qr failed: %s" % e, xbmc.LOGERROR)
                    state["error"] = "二维码生成失败：%s" % e
        elif mt == TYPE_SHOW_IMAGE:
            # 服务端给的是图片(URL 或 base64), 尽量加载
            if message.startswith("http"):
                # 网络图片: 加 cache-busting 参数, 避免 Kodi 缓存
                sep = "&" if "?" in message else "?"
                win.img.setImage(message + sep + "_cd2=%d" % int(time.time() * 1000))
                state["qr_shown"] = True
                state["status"] = _STATUS_TEXT.get(1, "等待扫码")
            else:
                # 可能是 base64 图片
                try:
                    raw = base64.b64decode(message)
                    win.show_qr_image(raw)
                    state["qr_shown"] = True
                    state["status"] = _STATUS_TEXT.get(1, "等待扫码")
                except Exception:
                    # 退化为按文本生成二维码
                    try:
                        win.show_qr_content(message)
                        state["qr_shown"] = True
                    except Exception:
                        pass
        elif mt == TYPE_CHANGE_STATUS:
            try:
                code = int(re.sub(r"[^0-9-]", "", message))
            except Exception:
                code = -1
            state["status"] = _STATUS_TEXT.get(code, message or "处理中…")
        elif mt == TYPE_CLOSE:
            # CLOSE(type=3) 只代表"本次授权会话结束"(用户确认后服务端就推它),
            # 不代表登录失败: 115open 写入 CD2 账号列表通常还滞后几秒。
            # 因此这里只打标记, 不设 done —— 交给主循环继续轮询宽限期,
            # 否则会在账号尚未写入时误报"未检测到 115open"(实测踩过)。
            state["stream_closed"] = True
            state["close_reason"] = message
            log("QR stream CLOSE msg=%r -> 进入账号写入等待期" % message)
        elif mt == TYPE_ERROR:
            state["error"] = message or "登录失败"
            state["done"] = True

    # 在后台线程跑流式 RPC, 主线程驱动窗口与状态刷新
    import threading
    result = {}
    # 扫码成功判据: 不依赖服务端是否推送 CLOSE 帧(实测服务端只推二维码内容帧,
    # 用户点同意后没有 CLOSE), 而是轮询账号列表 —— 115open 真正写入才算成功。
    state["login_detected"] = False
    # 单次扫码流的最长等待时间。注意: 这不是"刷新间隔"——本次运行只会申请
    # 一次二维码, 绝不循环重申请(115 会对高频申请的 IP 封禁)。
    QR_STREAM_TIMEOUT = 300

    def worker():
        # 关键安全约束: 本次运行只调用一次 APILogin115OpenQRCode。
        # 严禁任何 while 循环 / 定时自动刷新去重复申请二维码, 否则会触发
        # 115 的风控导致 IP 被封。二维码过期时由用户按返回键退出后,
        # 自己决定何时重新运行脚本, 把申请节奏交给用户控制。
        grpc = GRPCWeb(token=token, timeout=QR_STREAM_TIMEOUT)
        ok, frames, status, msg = grpc.stream(
            "APILogin115OpenQRCode", b"", on_frame=on_frame,
            timeout=QR_STREAM_TIMEOUT,
            check_abort=lambda: win.aborted or state["done"])
        result["ok"] = ok
        result["status"] = status
        result["msg"] = msg
        result["frames"] = len(frames)
        result["finished"] = True
        log("QR stream ended ok=%s status=%s msg=%r frames=%d"
            % (ok, status, msg, len(frames)))

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    start = time.time()
    last_status = None
    last_poll = 0
    poll_result = None  # 缓存最近一次账号列表轮询的结果, 供后续验证复用
    # 收到 CLOSE(或流结束)后继续轮询账号列表的宽限时间。115 授权会话结束时
    # 账号往往还没写进 CD2, 立刻判定失败必然误报(实测: CLOSE 后约 1-2 秒才写入)。
    session_end = 0.0
    CLOSE_GRACE = QR_CLOSE_GRACE

    while not win.aborted and not state["done"]:
        if last_status != state["status"]:
            win.set_status(state["status"])
            last_status = state["status"]

        # 每 2 秒轮询一次账号列表, 检测扫码是否已把 115open 写入 cd2。
        # 这是"查询账号列表", 不是"申请二维码", 不触发 115 的申请频率限制。
        if time.time() - last_poll >= 2:
            last_poll = time.time()
            apis_now, perr = api_get_all_apis(token)
            if apis_now is not None:
                poll_result = apis_now
                names_now = [a.get("name", "") for a in apis_now]
                log("poll APIs: %s (err=%s)" % (names_now, perr))
                if any(a.get("name", "").lower() == "115open" for a in apis_now):
                    log("poll detected 115open account -> login success")
                    state["login_detected"] = True
                    state["status"] = "授权成功，正在完成登录…"
                    win.set_status(state["status"])
                    state["done"] = True
                    break

        # 会话已结束(CLOSE 帧 / 流已结束)但账号还没写入 -> 进入宽限等待
        if not session_end and (state["stream_closed"] or result.get("finished")):
            session_end = time.time()
            if not state["login_detected"]:
                state["status"] = "授权已确认，正在等待账号写入…"
                win.set_status(state["status"])
            log("QR session ended (closed=%s finished=%s) -> poll grace %ds"
                % (state["stream_closed"], result.get("finished"), CLOSE_GRACE))
        if session_end and time.time() - session_end > CLOSE_GRACE:
            log("grace poll expired, 115open not in account list yet")
            break

        xbmc.sleep(200)
        if time.time() - start > 300:  # 5 分钟总超时
            state["error"] = "登录超时（超过 5 分钟未检测到授权结果，二维码可能已过期）"
            break

    user_aborted = win.aborted
    state["done"] = True  # 确保 worker 循环退出
    win.close()
    del win

    if state["error"]:
        xbmcgui.Dialog().ok("logincd2", "115open 登录失败：%s" % state["error"])
        return

    if user_aborted and not state["login_detected"] and not state["stream_closed"]:
        xbmcgui.Dialog().ok("logincd2", "已取消 115open 登录")
        return

    # 5) 校验 115open 已重新登录。强制重新查询账号列表(轮询缓存可能是扫码前
    #    的旧数据), 并做短间隔重试 —— 账号写入 CD2 有滞后, 单次查询容易误判。
    #    注意: 这里只查账号列表, 不申请任何 115 二维码。
    attempts = 1 if state["login_detected"] else 8
    verify_ok = False
    for i in range(attempts):
        xbmc.sleep(500 if i == 0 else 2000)
        apis2, verr = api_get_all_apis(token)
        if apis2 is None:
            log("verify GetAllCloudApis failed: %s" % verr, xbmc.LOGWARNING)
            continue
        verify_ok = any(a.get("name", "").lower() == "115open" for a in apis2)
        if verify_ok:
            break
    log("final verify 115open=%s (attempts=%d)" % (verify_ok, attempts))

    if verify_ok:
        head = "115open 登录完成！"
    elif state["stream_closed"]:
        # 服务端已回 Confirmed/CLOSE, 但账号列表还没刷出来。不阻断后续挂载,
        # 最终以挂载目录是否真的出现 115open 为准(下面第 7 步会再判一次)。
        head = ("已收到 115 的授权确认，但账号列表暂未刷出 115open（写入可能滞后）。")
    else:
        head = "115open 登录流程已结束，但未检测到新账号，请检查。"

    # 6) 关键：确保挂载点存在并重建 FUSE 通道。
    #    不论本次是否新建 115open 账号, 只要账户已登录就应保证挂载目录可用:
    #    退出账户会删除目录与 config.toml 配置, 需要重新创建并挂载。
    remount_ok = False
    remount_err = ""
    if logged_in:
        try:
            xbmcgui.Dialog().notification(
                "logincd2", "正在重新挂载网盘…", xbmcgui.NOTIFICATION_INFO, 3000)
        except Exception:
            pass
        remount_ok, remount_err = api_remount(token, MOUNT_PATH)
        log("remount ok=%s err=%s" % (remount_ok, remount_err))

    # 7) 用实际目录访问来确认挂载是否真正恢复 (API 的 isMounted 只是配置状态)
    xbmc.sleep(1500)
    accessible, names = mount_is_accessible(MOUNT_PATH)
    if not accessible and remount_ok:
        # 挂载命令成功但 FUSE 尚未就绪, 再等一会重试
        xbmc.sleep(3000)
        accessible, names = mount_is_accessible(MOUNT_PATH)

    if accessible:
        # 找 115open 子目录作为进一步佐证
        has_115 = "115open" in [str(n) for n in names]
        detail = "挂载目录可访问"
        if has_115:
            detail += "，115open 已出现"
            # 目录里真的挂出了 115open 就是最硬的证据, 以此为准,
            # 避免"账号列表刷新滞后"导致成功却报失败(实测踩过)。
            if not verify_ok:
                verify_ok = True
                head = "115open 登录完成！"
        elif names:
            detail += "，内容：%s" % ", ".join(str(n) for n in names[:5])
        msg = "%s\n挂载点 %s：%s" % (head, MOUNT_PATH, detail)
        if not verify_ok:
            msg += ("\n若稍后仍看不到 115open，可先在 Kodi 里刷新该目录；"
                    "请勿在短时间内反复运行脚本重新扫码，"
                    "以免被 115 限制申请。")
    else:
        msg = ("%s\n挂载点 %s 仍不可访问：%s\n"
               "请到 CloudDrive2 Web 界面检查挂载设置，或重启 cd2 服务。"
               % (head, MOUNT_PATH, remount_err or names))
    xbmcgui.Dialog().ok("logincd2", msg)
    log("logincd2 done, verify_ok=%s remount_ok=%s accessible=%s"
        % (verify_ok, remount_ok, accessible))


if __name__ == "__main__":
    main()
