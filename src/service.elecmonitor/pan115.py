# -*- coding: utf-8 -*-
"""115 网盘接入层：登录状态、扫码登录、Cookie 登录、目录浏览。

两种后端，运行期自动选择（也可用 config.json 的 `pan_backend` 强制）：

  * ``juku``  —— 巨库守护进程（默认 http://127.0.0.1:17654）。装了巨库的用户走这条，
    与盒子端播放链路（plugin://plugin.video.juku/?action=play_user_pan…）共用同一份
    登录会话，不会出现「网页显示已登录、Kodi 播放说未授权」的双份状态。
  * ``local`` —— 本插件自己登。没有巨库、或不想用巨库的用户走这条：扫码 / Cookie
    两种方式都直连 115 官方接口，凭证只落在本机的一个 JSON 文件里（0600）。

选择规则：`pan_backend = auto`（默认）时先探测巨库，通则用 juku、不通则用 local；
探测有缓存，巨库中途挂掉也不会每次请求都等超时。`pan_backend = juku` / ``local``
则强制一种（强制 juku 而巨库不可用时，如实报错，不悄悄换后端）。

对上层只暴露稳定、精简的字段，页面不需要知道后端是谁。
仅使用 Python 标准库（LibreELEC 只读根分区，无法 pip 安装）。
"""

import base64
import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

APP_NAME = "elec-monitor"
PROVIDER = "CLOUD115"
UA = "%s/1.7 (LibreELEC; pan115)" % APP_NAME

# 巨库守护进程
JUKU_API = os.environ.get("ELEC_JUKU_API", "http://127.0.0.1:17654").rstrip("/")

# 后端模式
MODE_AUTO = "auto"
MODE_JUKU = "juku"
MODE_LOCAL = "local"
_MODE = MODE_AUTO

# 巨库探测：成功缓存久一点，失败也缓存，避免每次点开面板都卡 1.5 秒
PROBE_TTL_OK = 60.0
PROBE_TTL_FAIL = 20.0
PROBE_TIMEOUT = 1.5
_probe = {"ts": 0.0, "ok": False}

# 登录同步失败时的一次性兜底：巨库收了凭证却用不了（它不校验 token），
# 这时把浏览切回本地，避免「状态显示已登录、点进去 500」。
_force_local = {"on": False}
# 当前选中的扫码端（115 官方命名空间）；巨库那份只是同步过去给它自己用
_client_type = {"key": "alipaymini"}
# 把 Cookie 交给巨库后，等它真的能列目录的时间（巨库不校验 token，只能真打一次）
JUKU_SYNC_WAIT = 12.0
# 巨库说「已登录」时多久去真验一次（它只记有没有存过 token，过期了也报 true）
JUKU_TRUTH_TTL = 60.0
# 临时性故障（限流/超时）熬多久才改判失效：中途只标注、不踢人
TRANSIENT_GRACE = 180.0
_juku_verify = {"ts": 0.0, "ok": None, "why": "", "fail_ts": 0.0}

# ---- 115 官方接口（local 后端用） ----
UA_WEB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
# 扫码接口按「客户端命名空间」区分：/api/1.0/<client>/1.0/...
# alipaymini / wechatmini / 115android / 115ios / 115ipad / tv / web 都实测能发码，
# 换证同理。自己发码的好处是：确认后的 Set-Cookie 落在我们手里，能直接给用户复制。
QR_TOKEN_TPL = "https://qrcodeapi.115.com/api/1.0/%s/1.0/token"
QR_IMAGE_TPL = "https://qrcodeapi.115.com/api/1.0/%s/1.0/qrcode"
QR_LOGIN_TPL = "https://passportapi.115.com/app/1.0/%s/1.0/login/qrcode"
_QR_CLIENT_RE = re.compile(r"^[a-zA-Z0-9_]{2,24}$")
API_QR_STATUS = "https://qrcodeapi.115.com/get/status/"
API_NAV = "https://my.115.com/?ct=ajax&ac=nav"
API_FILES = "https://webapi.115.com/files"
API_SEARCH = "https://webapi.115.com/files/search"
API_DOWNLOAD = "https://webapi.115.com/files/download"
API_VIDEO = "https://webapi.115.com/files/video"

# ---- 请求节奏（照巨库的做法搬过来的）----
# 巨库跑了好几年没被限流，靠的就是「一条一条喂」：
#   1. 同一个时刻只有一条请求在飞，前后至少隔 REQ_GAP 秒；
#   2. 一页就要 1150 条（limit=1150），能一次拿完绝不翻页；
#   3. 传输层抖动（超时 / 429 / 5xx）退一步重试，不把一次抖动当结论。
REQ_GAP = 0.30           # 两条请求之间的最小间隔（秒）
REQ_RETRIES = 2          # 传输层失败的重试次数（含首次共 3 次机会）
PAGE_MAX = 1150          # 115 一页最多给这么多：实测 limit=1150 照给
_req_lock = threading.Lock()
_req_last = [0.0]


def _throttle():
    """把本进程打到 115 的请求串成一条线，并拉开最小间隔。

    2.9 那次搜索把账号送进 405 封锁，就是因为几十个线程各扫各的目录，
    一秒钟打出二十多次 /files。现在浏览、搜索、取直链共用这一条通道：
    谁要发请求先排队，上一条发完 REQ_GAP 秒才轮到下一条。排队是阻塞的，
    所以调用方不需要自己 sleep。
    """
    with _req_lock:
        wait = _req_last[0] + REQ_GAP - time.time()
        if wait > 0:
            time.sleep(wait)
        _req_last[0] = time.time()

# /get/status/ 是长轮询：没人扫码时它会一直挂着（约 30 秒）。
# 我们只等 4 秒，超时当「还没消息」处理，前端 3 秒一次的节奏刚好接得上。
QR_POLL_TIMEOUT = 4.0

# 与巨库前端一致的默认扫码端；实际以守护进程返回为准
CLIENT_TYPES = [
    {"key": "alipaymini", "name": "支付宝小程序", "desc": "推荐，最不易与常用设备互踢"},
    {"key": "wechatmini", "name": "微信小程序", "desc": "微信小程序端"},
    {"key": "115android", "name": "Android 客户端", "desc": "115 Android 官方客户端"},
    {"key": "115ios", "name": "iOS 客户端", "desc": "115 iOS 官方客户端"},
    {"key": "115ipad", "name": "iPad 平板端", "desc": "115 iPad 平板客户端"},
    {"key": "tv", "name": "电视端", "desc": "115 TV 大屏 / 电视端"},
    {"key": "web", "name": "网页端", "desc": "115 网页端"},
]
# local 后端只有官方网页扫码这一种，没得选（115 的扫码端差异只在巨库那套协议里）

_status_cache = {"ts": 0.0, "data": None}
_status_lock = threading.Lock()
STATUS_TTL = 3.0

_local_cache = {"ts": 0.0, "data": None}      # local 后端的状态缓存
_local_lock = threading.Lock()
LOCAL_STATUS_TTL = 120.0                      # 115 的登录态不常变，别每次都验

# 最近一次「115 要求账号安全验证」的记录（code 911）。凭证是好的，只是 115
# 不给播放地址；这个不进 _local_cache，单独记，页面能一眼看到「要验证」。
_risk_state = {"ts": 0.0, "msg": ""}
RISK_TTL = 1800.0

_session_lock = threading.Lock()
_SESSION_PATH = os.environ.get("ELEC_PAN_SESSION") or ""


class PanError(Exception):
    """给页面看的错误：文案已经是人话，不再包一层英文堆栈。"""


# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------
def set_api(url):
    """启动时用 config.json 里的 juku_api 覆盖默认地址。"""
    global JUKU_API
    url = (url or "").strip().rstrip("/")
    if url:
        JUKU_API = url
        _probe["ts"] = 0.0


def set_mode(mode):
    """config.json 的 pan_backend：auto / juku / local，非法值按 auto 处理。"""
    global _MODE
    mode = (mode or "").strip().lower()
    if mode not in (MODE_AUTO, MODE_JUKU, MODE_LOCAL):
        mode = MODE_AUTO
    if mode != _MODE:
        _MODE = mode
        _probe["ts"] = 0.0
        _drop_status_cache()


def set_session_path(path):
    """测试与自定义部署用：把本地凭证放到别处。"""
    global _SESSION_PATH
    path = (path or "").strip()
    if path:
        _SESSION_PATH = path


def _mode():
    return _MODE


# --------------------------------------------------------------------------
# 巨库探测 / 后端选择
# --------------------------------------------------------------------------
def juku_alive(force=False):
    now = time.time()
    if not force:
        ttl = PROBE_TTL_OK if _probe["ok"] else PROBE_TTL_FAIL
        if _probe["ts"] and now - _probe["ts"] < ttl:
            return _probe["ok"]
    ok = False
    try:
        _call("/api/pan/status", timeout=PROBE_TIMEOUT)
        ok = True
    except PanError:
        ok = False
    _probe["ts"] = now
    _probe["ok"] = ok
    return ok


def backend(force=False):
    """返回本次调用该走哪个后端：'juku' 或 'local'。"""
    if _force_local["on"]:
        return MODE_LOCAL
    if _MODE == MODE_JUKU:
        return MODE_JUKU
    if _MODE == MODE_LOCAL:
        return MODE_LOCAL
    return MODE_JUKU if juku_alive(force=force) else MODE_LOCAL


def backend_info():
    """给页面/排障用：当前模式、实际后端、巨库是否可达、本地是否已存凭证。"""
    be = backend()
    sess = _session_load()
    return {
        "mode": _mode(),
        "backend": be,
        "juku_api": JUKU_API,
        "juku_online": (be == MODE_JUKU) if _mode() == MODE_AUTO else juku_alive(),
        "local_session": bool(sess and sess.get("cookie")),
    }


# --------------------------------------------------------------------------
# 巨库 HTTP 客户端
# --------------------------------------------------------------------------
def _call(path, params=None, payload=None, timeout=12):
    url = JUKU_API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None
    headers = {"Accept": "application/json", "User-Agent": UA}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        raw_err = ""
        try:
            raw_err = exc.read().decode("utf-8", "replace")
        except Exception:                     # noqa: BLE001
            pass
        # 巨库的错误体常常是一整串 JSON，原样贴给学生看没人愿意读：
        # 能取出 error / message 就只留那句话，取不到才按原文截断
        msg = ""
        try:
            obj = json.loads(raw_err or "{}")
            if isinstance(obj, dict):
                for key in ("error", "message", "msg", "errmsg"):
                    val = obj.get(key)
                    if isinstance(val, str) and val.strip():
                        msg = val.strip()
                        break
        except ValueError:
            pass
        if not msg:
            msg = raw_err.strip()[:180]
        raise PanError("巨库服务返回 HTTP %s%s" % (exc.code, ("：" + msg) if msg else ""))
    except (urllib.error.URLError, OSError) as exc:
        raise PanError("未连接到巨库服务（%s）：%s" % (JUKU_API, getattr(exc, "reason", exc)))
    try:
        obj = json.loads(raw or "{}")
    except ValueError:
        raise PanError("巨库服务返回了非 JSON 内容")
    if not isinstance(obj, dict):
        raise PanError("巨库服务返回格式异常")
    return obj


# --------------------------------------------------------------------------
# 115 官方 HTTP 客户端（local 后端）
# --------------------------------------------------------------------------
def _http(url, params=None, data=None, cookie=None, timeout=12, raw=False,
          with_headers=False, gate=True, retries=None):
    """发一条请求给 115。

    gate=True（默认）时先过 _throttle() 排队；扫码状态那种长轮询要传 gate=False，
    否则它一挂 4 秒，后面的浏览和搜索全被堵住。
    """
    if params:
        url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(url, data=body)
    # 逐条 add_header：部分 Python 版本对 Request(headers=dict) 的键校验更严
    req.add_header("User-Agent", UA_WEB)
    req.add_header("Accept", "application/json, text/plain, */*")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    if cookie:
        req.add_header("Cookie", cookie)
    tries = REQ_RETRIES if retries is None else retries
    payload = None
    headers = None
    last = ""
    for attempt in range(tries + 1):
        if gate:
            _throttle()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                payload = resp.read()
                headers = resp.headers
            break
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:180].strip()
            except Exception:                     # noqa: BLE001
                pass
            last = "115 返回 HTTP %s%s" % (exc.code, ("：" + detail) if detail else "")
            # 429/5xx 是「等一会就好」；4xx 其它（401/403/404）重试没用，直接抛
            if exc.code in (429, 500, 502, 503, 504) and attempt < tries:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise PanError(last)
        except (urllib.error.URLError, OSError) as exc:
            last = "无法连接 115 服务器：%s" % (getattr(exc, "reason", exc),)
            if attempt < tries:
                time.sleep(0.8 * (attempt + 1))
                continue
            raise PanError(last)
    if payload is None:
        raise PanError(last or "115 请求失败")
    if raw:
        return payload
    try:
        obj = json.loads(payload.decode("utf-8", "replace") or "{}")
    except ValueError:
        raise PanError("115 返回了非 JSON 内容")
    if not isinstance(obj, dict):
        raise PanError("115 返回格式异常")
    if with_headers:
        return obj, headers
    return obj


# --------------------------------------------------------------------------
# 本地凭证文件（local 后端）
# --------------------------------------------------------------------------
def _session_path():
    if _SESSION_PATH:
        return _SESSION_PATH
    try:
        import data_dir               # 4.8：凭证落在 addon_data，zip 升级不再丢
        return data_dir.get("pan115_session.json")
    except Exception:                 # noqa: BLE001 —— 没有 data_dir 的极端环境退回临时目录
        return os.path.join(tempfile.gettempdir(), "pan115_session.json")


def _session_load():
    path = _session_path()
    try:
        with open(path, "r", encoding="utf-8") as fp:
            obj = json.load(fp)
    except (OSError, ValueError):
        return {}
    if not isinstance(obj, dict):
        return {}
    if not str(obj.get("cookie") or "").strip():
        return {}
    return obj


def _session_save(obj):
    path = _session_path()
    tmp = path + ".tmp"
    try:
        try:
            import data_dir
            data_dir.ensure()
        except Exception:             # noqa: BLE001
            pass
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(obj, fp, ensure_ascii=False, indent=1)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError as exc:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise PanError("无法保存登录凭证（%s）：%s" % (path, exc))
    with _local_lock:
        _local_cache["ts"] = 0.0
        _local_cache["data"] = None


def _session_clear(reason=""):
    """删掉本地凭证。**必须**带原因 —— 这是唯一会让用户「突然掉线重扫」的动作，
    以前静默删除，日志里找不到任何痕迹，排查只能靠猜。"""
    path = _session_path()
    had = any(os.path.exists(p) for p in (path, path + ".tmp"))
    for p in (path, path + ".tmp"):
        try:
            os.remove(p)
        except OSError:
            pass
    if had:
        print("[pan115] 本地凭证已清空（%s）" % (reason or "未说明"),
              file=sys.stderr)
    with _local_lock:
        _local_cache["ts"] = 0.0
        _local_cache["data"] = None


def _risk_err_of(obj):
    """115 风控：账号异常，要求到手机 App 里做安全验证（code 911）。

    实测回包（播放时）：
      {"state":false,"error":"账号异常，请登录手机App验证激活。","code":911,
       "data":{"url":"http://captchaapi.115.com/?ac=security_code&..."}}
    这句里带「登录」二字，**但它不是凭证失效**：同一份 Cookie 的 nav 与
    /files 全部照常通过，只有「取播放地址」被拦。当成登录失效去清凭证，
    用户就会「一播放就掉线、只能重扫」（3.32 前的真凶）。
    """
    err = str(obj.get("error") or obj.get("msg") or "").strip()
    code = obj.get("code")
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = 0
    return code == 911 or "验证激活" in err or "账号异常" in err, err


def _risk_hint(err):
    """给用户看的话：说清「不是登录过期、别重扫」，并指出该去哪儿验证。"""
    return ("115 要求账号安全验证（%s）：这是 115 侧的风控，不是登录失效，"
            "不用重新扫码。请用手机 115 App 登录本账号，按提示完成「验证激活」"
            "（或打开 115 官网完成人机验证），完成后回来重播即可。"
            % (err or "code 911"))


def _note_risk(err):
    """记下这次风控，让状态接口能提示「已登录但要验证」。"""
    _risk_state["ts"] = time.time()
    _risk_state["msg"] = (err or "").strip()[:80]
    with _local_lock:
        _local_cache["ts"] = 0.0


def _risk_now():
    if _risk_state["msg"] and time.time() - _risk_state["ts"] < RISK_TTL:
        return _risk_state["msg"]
    return ""


def _auth_err_of(obj):
    """这条 115 回包是不是在说「你没登录」。返回 (是否, 原话)。

    先把风控（911）摘出去 —— 它的文案含「登录」，但跟凭证无关。
    """
    err = str(obj.get("error") or obj.get("msg") or "").strip()
    if _risk_err_of(obj)[0]:
        return False, err
    code = obj.get("errNo")
    if code is None:
        code = obj.get("errno")
    try:
        code = int(code)
    except (TypeError, ValueError):
        code = 0
    return (bool(err) and ("登录" in err)) or code == 990001, err


def _on_auth_error(cookie, err, where):
    """接口说「请先登录」时，先独立复验一次；确证凭证真废了才清。

    115 常把「参数不对 / 风控 / 客户端类型不符 / 文件太大」也塞成一句
    「请先登录，后操作！」。以前这里直接 _session_clear()，于是
    「登录后播放一个文件就掉线、要重新扫码」—— 而凭证其实还好好的。
    返回 True 表示凭证确实失效（已清空），False 表示只是这条接口拒绝。
    """
    why = (err or "").strip()[:80]
    try:
        valid, info = _verify_cookie(cookie)
    except PanError as exc:
        print("[pan115] %s 回「%s」，但复验时连不上 115：%s（凭证保留，稍后再判）"
              % (where, why, exc), file=sys.stderr)
        return False
    if valid:
        print("[pan115] %s 回「%s」，nav 复验通过 → 凭证仍有效，不清（是这条接口自己拒绝）"
              % (where, why), file=sys.stderr)
        return False
    print("[pan115] %s 回「%s」，nav 复验也失败（%s）→ 凭证确已失效，清空本地会话"
          % (where, why, (info or {}).get("error") or "未给出原因"), file=sys.stderr)
    _session_clear(reason="%s 报登录失效，且 nav 复验失败" % where)
    return True


def cookie_uid(cookie):
    m = re.search(r"(?:^|;\s*)UID=([^;]+)", cookie or "", re.I)
    return m.group(1).strip() if m else ""


# --------------------------------------------------------------------------
# 登录状态
# --------------------------------------------------------------------------
def _normalize_status(raw):
    info = (raw or {}).get(PROVIDER) or {}
    return {
        "ok": True,
        "online": True,
        "backend": MODE_JUKU,
        "provider": PROVIDER,
        "logged_in": bool(info.get("logged_in") or info.get("is_logged_in") or info.get("token")),
        "vip": bool(info.get("is_vip")),
        "qps": info.get("qps") or 0,
        "concurrency": info.get("concurrency") or 0,
        "save_dir": info.get("save_dir") or "",
    }


def _juku_status(fresh=False):
    now = time.time()
    if not fresh:
        with _status_lock:
            hit = _status_cache["data"]
            if hit is not None and now - _status_cache["ts"] < STATUS_TTL:
                return dict(hit)
    try:
        data = _normalize_status(_call("/api/pan/status", timeout=8))
    except PanError as exc:
        # 巨库在探测之后掉线：不要把「未登录」的锅甩给用户，
        # 标成离线并带上原因，下次请求会自动重新探一次
        _probe["ts"] = 0.0
        data = {"ok": False, "online": False, "backend": MODE_JUKU,
                "provider": PROVIDER, "logged_in": False, "vip": False,
                "error": str(exc)}
    with _status_lock:
        _status_cache["ts"] = now
        _status_cache["data"] = dict(data)
    # 巨库的 logged_in 不可全信：它只记「有没有存过 token」，凭证过期了也照报 true。
    # 每分钟真列一次根目录，把话说实 —— 否则页面显示已登录，点进去却 500。
    if data.get("logged_in"):
        data = _juku_truth_check(data, force=fresh)
    return data


_PROBE_KEYWORD = "elec-probe-9f3a"     # 真验登录用：几乎不可能命中的关键词
# 115 的「临时性」故障：限流 / 网关 / 超时 / 连不上。
# 这些绝不能当成「凭证失效」—— 否则一次抖动就把用户踢回未登录，而登录其实好好的。
_TRANSIENT_HINTS = ("405", "429", "502", "503", "504", "too many", "rate limit",
                    "限流", "频繁", "超时", "timeout", "timed out",
                    "无法连接", "connection refused", "connection reset",
                    "temporarily", "unavailable")
# 只要话里点到这些东西，就是「凭证本身的问题」，跟限流无关（巨库把 500 也用来报凭证失效）
_AUTH_HINTS = ("登录", "凭证", "cookie", "授权", "鉴权", "失效", "990001")


def _is_transient(msg):
    """这条错误是「等一会就好」还是「凭证真废了」。"""
    low = (msg or "").lower()
    if any(h in low for h in _AUTH_HINTS):
        return False
    return any(h in low for h in _TRANSIENT_HINTS)


def _juku_verify_view(data):
    """把「上次真验的结论」贴到状态上：True 原样、False 改判、None 只标注。"""
    ok = _juku_verify["ok"]
    if ok is True:
        return data
    out = dict(data)
    if ok is False:
        out["logged_in"] = False
        out["error"] = "115 凭证已失效（%s），请重新登录" % (_juku_verify["why"] or "登录超时")
        return out
    # 不确定（限流/超时）：保持已登录，只说明这次没验上
    if _juku_verify["why"]:
        out["note"] = "115 暂时没响应（%s），正在重试；凭证本身没被判定失效" % (
            _juku_verify["why"][:60],)
    return out


def _juku_truth_check(data, force=False):
    """巨库说「已登录」时，真打一次上游验一验 —— 但只在能分辨的情况下下结论。

    探针用 /api/user_search（关键词用一个几乎不可能命中的串）而不是列目录：
      · 搜索和列目录是两条不同的上游接口，115 限流常常只挡其中一条，
        拿被挡的那条当探针，会把「限流」误判成「登录失效」；
      · 搜索只回一句话，比拉一整页目录轻得多。
    临时性故障（405/5xx/超时）不算失效：状态保持已登录、只标注正在重试，
    连续 TRANSIENT_GRACE 秒都失败才改判 —— 否则一次抖动就把用户踢下线。
    """
    now = time.time()
    if not force and now - _juku_verify["ts"] < JUKU_TRUTH_TTL:
        return _juku_verify_view(data)
    try:
        _call("/api/user_search",
              params={"provider": PROVIDER, "keyword": _PROBE_KEYWORD}, timeout=12)
        _juku_verify["ts"], _juku_verify["ok"], _juku_verify["why"] = now, True, ""
        _juku_verify["fail_ts"] = 0.0
        return data
    except PanError as exc:
        why = str(exc)
        _juku_verify["why"] = why
        if _is_transient(why):
            if not _juku_verify["fail_ts"]:
                _juku_verify["fail_ts"] = now
            if now - _juku_verify["fail_ts"] < TRANSIENT_GRACE:
                _juku_verify["ok"] = None            # 先不定性，20 秒后再试
                _juku_verify["ts"] = now - JUKU_TRUTH_TTL + 20
                return _juku_verify_view(data)
        _juku_verify["ts"], _juku_verify["ok"] = now, False
        _juku_verify["fail_ts"] = 0.0
        return _juku_verify_view(data)


def _drop_status_cache():
    with _status_lock:
        _status_cache["ts"] = 0.0
        _status_cache["data"] = None


def _verify_cookie(cookie, timeout=10):
    """用 115 的导航接口验一次 Cookie，返回 (是否有效, 用户信息 dict)。"""
    obj = _http(API_NAV, cookie=cookie, timeout=timeout)
    if not obj.get("state"):
        msg = str(obj.get("error") or obj.get("message") or "凭证无效").strip()
        return False, {"error": msg}
    data = obj.get("data")
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        data = {}
    return True, {
        "name": str(data.get("user_name") or data.get("nickname") or "").strip(),
        "vip": bool(data.get("is_vip") or data.get("vip")),
    }


def _local_note():
    if _force_local["on"]:
        return "本地登录（巨库没接上这份凭证，已切回本地浏览）"
    return "本地登录（未使用巨库服务）"


def _local_status(fresh=False):
    now = time.time()
    if not fresh:
        with _local_lock:
            hit = _local_cache["data"]
            if hit is not None and now - _local_cache["ts"] < LOCAL_STATUS_TTL:
                return dict(hit)
    sess = _session_load()
    if not sess:
        data = {"ok": True, "online": True, "backend": MODE_LOCAL,
                "provider": PROVIDER, "logged_in": False, "vip": False,
                "qps": 0, "concurrency": 0, "save_dir": "",
                "account": "", "note": _local_note()}
        with _local_lock:
            _local_cache["ts"] = now
            _local_cache["data"] = dict(data)
        return data
    cookie = str(sess.get("cookie") or "")
    valid, info = False, {}
    try:
        valid, info = _verify_cookie(cookie)
    except PanError as exc:
        # 网络不通 ≠ 凭证失效：保留「已登录」但标注待校验，
        # 否则临时断网会让页面把用户踢成未登录
        data = {"ok": True, "online": True, "backend": MODE_LOCAL,
                "provider": PROVIDER, "logged_in": True, "vip": bool(sess.get("vip")),
                "qps": 0, "concurrency": 0, "save_dir": "",
                "account": sess.get("name") or "",
                "note": "本地登录（本次校验失败：%s）" % exc}
        with _local_lock:
            _local_cache["ts"] = now - LOCAL_STATUS_TTL + 30   # 30 秒后重验
            _local_cache["data"] = dict(data)
        return data
    if valid and (info.get("name") or info.get("vip")):
        sess["name"] = info.get("name") or sess.get("name") or ""
        sess["vip"] = bool(info.get("vip", sess.get("vip")))
        try:
            _session_save(sess)
        except PanError:
            pass
    data = {"ok": True, "online": True, "backend": MODE_LOCAL,
            "provider": PROVIDER, "logged_in": bool(valid),
            "vip": bool(info.get("vip", sess.get("vip"))) if valid else False,
            "qps": 0, "concurrency": 0, "save_dir": "",
            "account": (info.get("name") if valid else "") or (sess.get("name") or ""),
            "note": _local_note(), "warn": _risk_now()}
    if not valid:
        data["error"] = "凭证已失效，请重新登录：%s" % (info.get("error") or "")
        data["error"] = data["error"].strip()
    with _local_lock:
        _local_cache["ts"] = now
        _local_cache["data"] = dict(data)
    return data


def status(fresh=False):
    be = backend()
    if be == MODE_JUKU:
        st = _juku_status(fresh=fresh)
        if not st.get("logged_in"):
            # 巨库那边没登录（凭证过期 / 被它自己丢掉）时，插件手里那份凭证往往还有效。
            # 这种情况别让用户白扫一次码：验一下本地凭证，真能用就直接切本地继续用。
            local = _local_status(fresh=fresh)
            if local.get("logged_in"):
                _force_local["on"] = True
                local = dict(local)
                local["note"] = "巨库那边显示未登录，已改用插件自己的 115 凭证"
                return local
        return st
    return _local_status(fresh=fresh)


# --------------------------------------------------------------------------
# 扫码登录
# --------------------------------------------------------------------------
def qr_new(client_type="alipaymini"):
    """发一张二维码。

    不再问巨库要码：巨库只把扫描结果转成自己的登录态，Cookie 留在它内部，
    我们拿不到，也就没法给用户复制。改成直接用 115 官方按客户端命名空间
    发码，确认后换证的 Set-Cookie 就在我们手里。
    """
    ct = _norm_client(client_type)
    _client_type["key"] = ct
    return _local_qr_new(ct)


def _encode_key(uid, t, sign, ct="web"):
    raw = json.dumps({"u": uid, "t": t, "s": sign, "c": ct},
                     separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_key(key):
    key = (key or "").strip()
    pad = "=" * (-len(key) % 4)
    try:
        raw = base64.urlsafe_b64decode((key + pad).encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except (ValueError, TypeError, base64.binascii.Error):
        raise PanError("二维码标识无效，请刷新后重试")
    uid = str(obj.get("u") or "")
    if not uid:
        raise PanError("二维码标识无效，请刷新后重试")
    ct = str(obj.get("c") or "web")
    if not _QR_CLIENT_RE.match(ct):
        ct = "web"
    return uid, obj.get("t") or 0, str(obj.get("s") or ""), ct


def _norm_client(ct):
    ct = (ct or "").strip()
    return ct if _QR_CLIENT_RE.match(ct) else "alipaymini"


def _local_qr_new(ct):
    ct = _norm_client(ct)
    obj = _http(QR_TOKEN_TPL % ct, timeout=15)
    if not obj.get("state") or not isinstance(obj.get("data"), dict):
        raise PanError("115 没有返回扫码参数：%s"
                       % (obj.get("message") or obj.get("error") or "未知原因"))
    data = obj["data"]
    uid = str(data.get("uid") or "")
    t = data.get("time") or int(time.time())
    sign = str(data.get("sign") or "")
    if not uid or not sign:
        raise PanError("115 返回的扫码参数不完整")
    png = _http(QR_IMAGE_TPL % ct, params={"uid": uid, "time": t, "sign": sign},
                timeout=15, raw=True)
    if not bytes(png or b"")[:4] == b"\x89PNG":
        raise PanError("115 没有返回二维码图片")
    image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
    return {"ok": True, "key": _encode_key(uid, t, sign, ct), "image": image,
            "image_url": "", "client_type": ct, "backend": backend(),
            "official": True}


def qr_status(key):
    key = (key or "").strip()
    if not key:
        raise PanError("缺少二维码标识，请刷新后重试")
    return _local_qr_status(key)


def _cookie_from_qr(obj):
    """从扫码状态回包里挖 Cookie：115 不同版本放在不同位置。"""
    stack = [obj]
    seen = 0
    while stack and seen < 200:
        cur = stack.pop()
        seen += 1
        if isinstance(cur, dict):
            cand = cur.get("cookie") or cur.get("cookies")
            txt = ""
            if isinstance(cand, str):
                txt = cand
            elif isinstance(cand, dict):
                txt = "; ".join("%s=%s" % (k, v) for k, v in cand.items())
            if "uid=" in txt.lower() and "seid=" in txt.lower():
                return txt
            for v in cur.values():
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(cur, list):
            stack.extend([v for v in cur if isinstance(v, (dict, list))])
    return ""


def _cookies_from_headers(headers):
    """从 Set-Cookie 里拼出 115 的凭证串（UID / CID / SEID / KID）。"""
    want = ("UID", "CID", "SEID", "KID")
    got = {}
    pairs = []
    try:
        pairs = headers.get_all("Set-Cookie") or []
    except AttributeError:
        raw = headers.get("Set-Cookie") or ""
        pairs = [raw] if raw else []
    for line in pairs:
        first = str(line).split(";", 1)[0].strip()
        if "=" not in first:
            continue
        k, v = first.split("=", 1)
        k = k.strip().upper()
        if k in want and v.strip():
            got[k] = v.strip()
    if not got.get("UID") or not got.get("SEID"):
        return ""
    return "; ".join("%s=%s" % (k, got[k]) for k in want if got.get(k))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不许 urllib 自动跟跳转。

    115 换证经常用 302 把凭证挂在 Set-Cookie 上：urllib 默认会跟过去，
    而且不带 CookieJar，跳转响应里的 Set-Cookie 就丢了 —— 表现就是
    「手机已确认，插件这边一直等不到登录」。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _login_try(url, data=None, timeout=12):
    """向 passportapi 发一次换证请求，把状态码/响应头/原始体原样拿回来。"""
    body = urllib.parse.urlencode(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body)
    req.add_header("User-Agent", UA_WEB)
    req.add_header("Accept", "application/json, text/plain, */*")
    if body is not None:
        req.add_header("Content-Type", "application/x-www-form-urlencoded")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as exc:      # 3xx/4xx/5xx 都走这里
        try:
            raw = exc.read()
        except Exception:                      # noqa: BLE001
            raw = b""
        return exc.code, exc.headers, raw
    except (urllib.error.URLError, OSError) as exc:
        raise PanError("无法连接 115 服务器：%s" % (getattr(exc, "reason", exc),))


def _qr_exchange(uid, sign, ct="web"):
    """扫码确认后的「换凭证」：这一步是一次性的，key 用过就失效。

    115 在 status=2 之后并不会把 Cookie 放进状态回包，要再向 passportapi
    要一次；凭证可能出现在 JSON 里，也可能只在 302 的 Set-Cookie 里。
    不同扫码端（alipaymini / wechatmini / 115android…）能换证的写法不一样，
    所以这里逐个试：先本命名空间，再退回 web —— Cookie 是账号级的，
    哪个命名空间换出来的都能用。
    """
    cts = []
    for c in (_norm_client(ct), "web"):
        if c not in cts:
            cts.append(c)
    tried = []
    for c in cts:
        base = QR_LOGIN_TPL % c
        qs = urllib.parse.urlencode({"account": uid, "sign": sign})
        for label, url, form in (
                ("POST", base, {"account": uid, "uid": uid, "sign": sign}),
                ("POST/", base + "/", {"account": uid, "sign": sign}),
                ("GET", base + "/?" + qs, None)):
            try:
                code, headers, raw = _login_try(url, form)
            except PanError as exc:
                tried.append("%s %s: %s" % (c, label, exc))
                continue
            txt = (raw or b"").decode("utf-8", "replace").strip()
            obj = None
            if txt:
                try:
                    obj = json.loads(txt)
                except ValueError:
                    obj = None
            cookie = _cookies_from_headers(headers)
            if not cookie and isinstance(obj, dict):
                cookie = _cookie_from_qr(obj)
            if cookie:
                print("[pan115] 扫码换证成功：%s %s（HTTP %s）"
                      % (c, label, code), file=sys.stderr)
                return cookie
            why = ""
            if isinstance(obj, dict):
                why = "%s/%s" % (obj.get("state"), obj.get("errno") or obj.get("code"))
                why += " " + str(obj.get("error") or obj.get("message") or "")[:40]
            tried.append("%s %s HTTP %s %s" % (c, label, code, why or txt[:40]))
            print("[pan115] 扫码换证失败：%s" % tried[-1], file=sys.stderr)
    raise PanError("115 拒绝换取登录凭证（%s）" % "；".join(tried[:3]))


_qr_log = {"key": "", "st": ""}


def _qr_note(key, st, raw=""):
    """扫码状态只在「变了」时打一行日志：排查「手机确认了但插件没动」全靠它。"""
    if _qr_log["key"] != key:
        _qr_log.update(key=key, st="")
    if _qr_log["st"] != st:
        _qr_log["st"] = st
        print("[pan115] 扫码状态 %s%s" % (st, ("：" + raw) if raw else ""),
              file=sys.stderr)


def _local_qr_status(key):
    uid, t, sign, ct = _decode_key(key)
    try:
        obj = _http(API_QR_STATUS, params={"uid": uid, "time": t, "sign": sign,
                                          "_": int(time.time() * 1000)},
                    timeout=QR_POLL_TIMEOUT, gate=False, retries=0)
    except PanError as exc:
        msg = str(exc)
        if "timed out" in msg or "超时" in msg:
            # 长轮询到点没有变化：等价于「还在等扫码」，不是错误
            return {"ok": True, "status": "pending", "raw": "long-poll timeout",
                    "backend": backend()}
        raise
    data = obj.get("data")
    if isinstance(data, str):              # 115 偶尔把 data 序列化成字符串
        try:
            data = json.loads(data)
        except ValueError:
            data = {}
    if not isinstance(data, dict):
        data = {}
    try:
        code = int(data.get("status", 0))
    except (TypeError, ValueError):
        code = 0
    msg = str(data.get("msg") or "").strip()
    if code >= 2:
        _qr_note(key, "confirmed", msg)
        cookie = _cookie_from_qr(obj)
        if not cookie:
            try:
                cookie = _qr_exchange(uid, sign, ct)
            except PanError as exc:
                raise PanError("已确认登录，但换取凭证失败：%s。"
                               "二维码是一次性的，请点「刷新二维码」重新扫码。"
                               % (exc,))
        out = {"ok": True, "status": "confirmed", "raw": msg or "confirmed"}
        try:
            out.update(_adopt_and_sync(cookie, source="qrcode"))
        except PanError as exc:
            print("[pan115] 扫码已确认，但保存凭证失败：%s" % exc, file=sys.stderr)
            raise PanError("已确认登录，但保存凭证失败：%s。"
                           "二维码是一次性的，请点「刷新二维码」重新扫码。" % (exc,))
        return out
    if code == 1:
        _qr_note(key, "scanned", msg)
        return {"ok": True, "status": "scanned", "raw": msg or "scanned",
                "backend": backend()}
    if "过期" in msg or "expire" in msg.lower():
        _qr_note(key, "expired", msg)
        return {"ok": True, "status": "expired", "raw": msg, "backend": backend()}
    _qr_note(key, "pending", msg)
    return {"ok": True, "status": "pending", "raw": msg or "pending",
            "backend": backend()}


def _local_adopt(cookie, source="cookie"):
    """落盘并返回状态；Cookie 明确无效时抛 PanError。

    校验那一步网络抖动**不能**当成「凭证坏了」：扫码换来的 Cookie 是一次性的，
    这里一否就把用户的扫码作废了，还得再扫一遍。所以网络类失败先存下来，
    由后续 /api/115/status 自动复验。
    """
    try:
        valid, info = _verify_cookie(cookie)
    except PanError as exc:
        print("[pan115] 凭证已拿到，校验时连不上 115：%s（先落盘，稍后自动复验）"
              % exc, file=sys.stderr)
        valid, info = True, {"name": "", "vip": False}
    if not valid:
        raise PanError("115 未接受这份 Cookie：%s" % (info.get("error") or "请重新获取"))
    _session_save({
        "cookie": cookie,
        "uid": cookie_uid(cookie),
        "name": info.get("name") or "",
        "vip": bool(info.get("vip")),
        "source": source,
        "ts": int(time.time()),
    })
    # 这里只回答「本地这份凭证好不好」，不能走 status()：
    # status() 在巨库报未登录且本地有效时会把后端切到 local，
    # 而后面的同步流程正要看「巨库在不在后端」，切早了就同步不了。
    return _local_status(fresh=True)


def _juku_sync(cookie):
    """把刚拿到的 Cookie 交给巨库，并**用真接口验一次**。

    巨库的 /api/manual_input 只把 token 存下来，不做校验 —— 存完
    /api/pan/status 立刻报 logged_in=true，可列目录却是 500「凭证无效」。
    所以不能信它的 logged_in，必须真打一次 /api/user_files。
    """
    try:
        _call("/api/manual_input", payload={"provider": PROVIDER, "token": cookie},
              timeout=20)
    except PanError as exc:
        return False, "提交给巨库失败：%s" % (exc,)
    _drop_status_cache()
    deadline = time.time() + JUKU_SYNC_WAIT
    last = ""
    while time.time() < deadline:
        try:
            _call("/api/user_files",
                  params={"provider": PROVIDER, "parent_file_id": ""}, timeout=12)
            _drop_status_cache()
            _juku_verify["ts"], _juku_verify["ok"], _juku_verify["why"] = time.time(), True, ""
            return True, ""
        except PanError as exc:
            last = str(exc)
            time.sleep(1.5)
    # 同步失败：凭证本身不认才清掉巨库那份「假已登录」（否则页面显示已登录却列不出目录）。
    # 限流/超时这类临时故障不清 —— 那份凭证还是好的，清了等于把用户踢下线。
    if not _is_transient(last):
        try:
            _call("/api/pan/logout", params={"provider": PROVIDER}, payload={}, timeout=10)
        except PanError:
            pass
    _drop_status_cache()
    return False, last or "巨库没能用这份凭证登录"


def _adopt_and_sync(cookie, source="cookie"):
    """落本地 + （后端是巨库时）同步给巨库；返回给页面看的登录结果。"""
    _local_adopt(cookie, source=source)
    out = {"cookie_saved": True}
    if backend() == MODE_JUKU:
        synced, why = _juku_sync(cookie)
        out["synced"] = synced
        if synced:
            _force_local["on"] = False
        else:
            out["sync_error"] = why
            # auto 模式下别让整个网盘瘫掉：巨库用不了这份凭证就退回本地浏览
            if _mode() == MODE_AUTO:
                _force_local["on"] = True
    st = status(fresh=True)
    out["login"] = st
    out["backend"] = st.get("backend") or backend()
    return out


# --------------------------------------------------------------------------
# Cookie 登录 / 退出 / 扫码端配置
# --------------------------------------------------------------------------
def login_cookie(cookie):
    cookie = (cookie or "").strip()
    if not cookie:
        raise PanError("请粘贴 115 网页端的 Cookie")
    if len(cookie) < 24:
        raise PanError("Cookie 太短，请复制完整的请求头 Cookie")
    low = cookie.lower()
    if "uid=" not in low:
        raise PanError("Cookie 里缺少 UID 字段，请确认复制的是完整 Cookie")
    missing = [k for k in ("cid=", "seid=") if k not in low]
    if missing:
        raise PanError("Cookie 里缺少 %s，请重新复制完整 Cookie"
                       % "/".join(k.upper().rstrip("=") for k in missing))
    # 不管后端是巨库还是本地，凭证都先落一份到插件自己的会话文件：
    # 这样「复制 Cookie」随时拿得到，巨库挂了也能退回本地浏览。
    res = _adopt_and_sync(cookie, source="cookie")
    st = res.get("login") or {}
    tail = {"backend": res.get("backend"), "status": st,
            "cookie_saved": True, "synced": res.get("synced"),
            "sync_error": res.get("sync_error")}
    if not st.get("logged_in"):
        out = {"ok": True, "logged_in": False, "pending": True}
        out.update(tail)
        out["hint"] = ("Cookie 已保存，但网盘这边还没确认登录：%s"
                       % (res.get("sync_error") or "请检查 Cookie 是否过期（需含 UID、CID、SEID）"))
        return out
    out = {"ok": True, "logged_in": True}
    out.update(tail)
    return out


def logout():
    """两边一起退：本地会话文件删掉，巨库那份（POST ?provider=）也清掉。"""
    _session_clear(reason="用户点了退出登录")
    with _local_lock:
        _local_cache["ts"] = 0.0
        _local_cache["data"] = None
    _force_local["on"] = False
    _juku_verify["ts"], _juku_verify["ok"], _juku_verify["why"] = 0.0, None, ""
    be = backend()
    if be == MODE_LOCAL:
        return {"ok": True, "logged_in": False, "backend": MODE_LOCAL}
    # 巨库的退出接口只认 POST + ?provider=<KEY>；用 GET 或 JSON body 都会报
    # unknown provider（实测），这里按它的前端写法来。
    try:
        _call("/api/pan/logout", params={"provider": PROVIDER}, payload={}, timeout=10)
    except PanError as exc:
        _drop_status_cache()
        raise PanError(str(exc))
    _drop_status_cache()
    return {"ok": True, "logged_in": False, "backend": MODE_JUKU}


def cookie_export():
    """给「复制 Cookie」按钮用：返回插件手里那份 115 凭证。

    只要是通过本插件登录（扫码 / 粘贴）的，Cookie 就一定在会话文件里；
    如果巨库是别处登录的，插件拿不到它的内部凭证，如实说明。
    """
    sess = _session_load()
    cookie = str(sess.get("cookie") or "").strip()
    if cookie:
        return {"ok": True, "cookie": cookie, "uid": sess.get("uid") or cookie_uid(cookie),
                "name": sess.get("name") or "", "vip": bool(sess.get("vip")),
                "source": sess.get("source") or "", "ts": sess.get("ts") or 0,
                "backend": backend(), "official": True}
    st = status(fresh=True)
    if st.get("logged_in"):
        return {"ok": False, "backend": st.get("backend"),
                "error": "这份凭证只存在巨库内部，插件读不到。用本插件重新登录一次就能复制。"}
    return {"ok": False, "backend": st.get("backend"),
            "error": "还没有登录 115 网盘"}


def client_types():
    return {"ok": True, "current": _client_type["key"], "types": CLIENT_TYPES,
            "backend": backend(), "official": True}


def set_client_type(client_type):
    ct = (client_type or "").strip()
    if not _QR_CLIENT_RE.match(ct):
        raise PanError("扫码端类型不合法")
    _client_type["key"] = ct
    if backend() == MODE_JUKU:
        # 巨库那边也同步一下（它自己发码时用），失败不影响我们发码
        try:
            _call("/api/pan/115/client_type", payload={"client_type": ct}, timeout=8)
        except PanError:
            pass
    return {"ok": True, "client_type": ct, "backend": backend()}


# --------------------------------------------------------------------------
# 目录浏览 / 直链（local 后端自己实现；juku 后端仍由 collector 直接问巨库）
# --------------------------------------------------------------------------
def juku_files(parent_id=""):
    """问巨库要一个目录的原始条目（走 _call，错误信息比裸 urlopen 有用）。

    巨库在 115 凭证失效时会返回 500 + JSON {"error": "…请重新扫码登录"}，
    _call 会把它拼进 PanError，页面就能原样显示「凭证失效」而不是
    「HTTP Error 500」这种没人看得懂的话。
    """
    obj = _call("/api/user_files",
                params={"provider": PROVIDER, "parent_file_id": parent_id or ""},
                timeout=15)
    return obj.get("files") or []


def _size_label(n):
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024.0
        i += 1
    return ("%.0f %s" if i == 0 else "%.1f %s") % (n, units[i])


# --------------------------------------------------------------------------
# 目录路径链（cid → ["媒体库", "剧集", …]）
#
# 为什么要它：115 的下载 CDN（cdnfhnfile.115.com）对扫码换来的凭证一律 403，
# 于是「在线播放」这条路对音频彻底不通。但这台机器上 115 已经用 CloudDrive
# 挂载成了本地目录（/storage/videos/CloudDrive/115/…），Kodi 设备端浏览 115
# 文件夹放音频毫无问题 —— 差别只在「播的是本地挂载文件，不是 115 直链」。
#
# 要把 cid 换成挂载路径就得知道这一层叫什么、上面几层叫什么。/files 的回包
# 里本来就带 path（根 → 当前目录的 {cid,name} 链），顺手存下来即可，不用为
# 此多发一个请求。没缓存过的 cid（比如从媒体库/搜索直接起播）才补一次
# limit=1 的列目录请求，只为了拿 path，且结果进缓存。
# --------------------------------------------------------------------------
_path_cache = {}               # cid -> [目录名, …]（不含「根目录」这一层）
_path_lock = threading.Lock()
PATH_CACHE_MAX = 300


def _remember_path(cid, path):
    """把 /files 回包里的 path 记成「名字链」。path 不是列表就当没有。"""
    key = str(cid or "0").strip() or "0"
    if not isinstance(path, list):
        return
    names = []
    for seg in path:
        if not isinstance(seg, dict):
            continue
        name = str(seg.get("name") or "").strip()
        if not name or str(seg.get("cid") or "") in ("", "0") or name == "根目录":
            continue
        names.append(name)
    with _path_lock:
        _path_cache[key] = names
        while len(_path_cache) > PATH_CACHE_MAX:
            _path_cache.pop(next(iter(_path_cache)))


def path_of(parent_id="", fetch=False):
    """cid → 从根算起的目录名列表；根目录返回 []，拿不到返回 None。

    ``fetch=False``（默认）只查缓存，不发请求：列目录时 /files 的回包已经
    顺手记过 path 了，绝大多数场景够用，也不给 115 增加任何负担。
    ``fetch=True`` 才在不知道时补一次 limit=1 的列目录请求，只为拿 path。
    """
    cid = str(parent_id or "").strip() or "0"
    try:
        cid = str(int(cid))
    except (TypeError, ValueError):
        cid = "0"
    if cid == "0":
        return []
    with _path_lock:
        if cid in _path_cache:
            return list(_path_cache[cid])
    if not fetch:
        return None
    try:
        list_page(cid, 0, 1)        # 只为了白拿 path（结果顺手进缓存）
    except PanError:
        return None
    except Exception:              # 网络抖动等：当作拿不到，调用方会退回直链
        return None
    with _path_lock:
        got = _path_cache.get(cid)
    return list(got) if got is not None else None


def list_page(parent_id="", offset=0, limit=200):
    """列出某个目录的一页，返回 (rows, total)。

    total 是接口给的条目总数；接口没给（或给的不是数字）时为 -1，调用方按
    「本页不满即到底」判断。字段口径与 list_dir 一致。
    """
    sess = _session_load()
    cookie = str(sess.get("cookie") or "")
    if not cookie:
        raise PanError("尚未登录 115 网盘，请先登录")
    cid = (parent_id or "").strip() or "0"
    try:
        cid = str(int(cid))
    except (TypeError, ValueError):
        cid = "0"
    payload = {"aid": 1, "cid": cid, "offset": int(offset), "limit": int(limit),
               "show_dir": 1, "o": "user_ptime", "asc": 0}
    # 参数必须走 query（GET）。3.1 及以前这里是 POST 塞 body，115 的 /files 不收
    # POST：照样回 HTTP 200，但 JSON 里是 {"state":false,"error":"405 METHOD
    # NOT ALLOWED","errNo":980005}，一条数据都不给。巨库一直用 GET，所以它从没
    # 碰到过这个「405」。（3.2 修）
    obj = _http(API_FILES, params=payload, cookie=cookie, timeout=15)
    if not obj.get("state"):
        err = str(obj.get("error") or "")
        if _auth_err_of(obj)[0]:
            _on_auth_error(cookie, err, "/files")
        if "METHOD NOT ALLOWED" in err.upper():
            raise PanError("115 拒绝了列目录请求（方法不被接受，errNo=%s）"
                           % (obj.get("errNo") or obj.get("errno") or "?"))
        raise PanError("读取 115 目录失败：%s" % (err or "未知原因"))
    # /files 回包里带 path：从根到当前目录的 {cid,name} 链。顺手记下来，就能把
    # cid 换成挂载目录里的相对路径（云盘挂载后可以直接当本地文件播，见
    # collector.pan_mount_dir）。这里不发额外请求，纯粹白拿。
    _remember_path(cid, obj.get("path"))
    try:
        total = int(obj.get("count"))
    except (TypeError, ValueError):
        total = -1
    rows = []
    for it in (obj.get("data") or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("n") or it.get("file_name") or "").strip()
        if not name:
            continue
        sub = str(it.get("cid") or "").strip()
        pick = str(it.get("pc") or it.get("pick_code") or "").strip()
        is_dir = bool(sub) and not str(it.get("fid") or "").strip()
        if is_dir:
            rows.append({"file_id": sub, "file_name": name, "is_folder": True,
                         "size": 0, "size_label": "", "pickcode": ""})
            continue
        fid = str(it.get("fid") or "").strip()
        rows.append({"file_id": pick or fid, "file_name": name, "is_folder": False,
                     "size": int(it.get("s") or 0),
                     "size_label": _size_label(it.get("s")),
                     "pickcode": pick})
    return rows, total


def list_dir(parent_id=""):
    """列出某个目录，返回与巨库 /api/user_files 对齐的条目。

    条目字段：file_id / file_name / is_folder / size / size_label / pickcode。
    文件夹的 file_id 用 cid，文件的 file_id 用 pickcode（本地取直链要用它）。
    一次请求就要 1150 条（巨库同款），大目录也不用翻页。
    """
    rows, _total = list_page(parent_id, 0, PAGE_MAX)
    return rows


def list_all(parent_id="", cap=1500):
    """把一个目录读完（最多 cap 条）。

    照巨库的做法：第一次就要 PAGE_MAX=1150 条，绝大多数目录一次就齐了。
    只有超过 1150 条的巨型目录才继续翻页，翻页走的是同一条限速通道，
    所以不会像 2.9 那样把几十个请求同时打上去。
    """
    out = []
    offset = 0
    while len(out) < cap:
        limit = min(PAGE_MAX, cap - len(out))
        rows, total = list_page(parent_id, offset, limit)
        out.extend(rows)
        offset += len(rows)
        if not rows or len(rows) < limit:
            break
        if total >= 0 and offset >= total:
            break
    if len(out) > cap:
        out = out[:cap]
    return out


def has_session():
    """插件自己手里有没有 115 凭证（有才谈得上「服务端目录内搜索」）。"""
    sess = _session_load()
    return bool(sess and sess.get("cookie"))


# --------------------------------------------------------------------------
# 搜索：交给 115 自己搜（服务端按 cid 限范围）
#
# 以前的实现是自己按目录逐个遍历子树（BFS），一个几百个子目录的分享目录
# 就是几千次 /files 请求 —— 115 的风控直接回 HTTP 405，而且是**账号级**的：
# 连巨库那份会话也一起被挡，页面于是显示成「掉登录」。实测这个 405 会持续
# 很久（十几分钟起），期间列目录全废，只有 /files/search 还能用。
#
# 115 的 /files/search 原生支持 cid 作用域（带 cid = 只在这个目录及其所有
# 子目录里搜），所以正确做法就是「一次请求让它自己搜」：
#   cid=0          → count=242（整盘）
#   cid=<某专辑>   → count=0（该专辑里确实没有带这个词的名字）
#   cid=<某分类>   → 4 条，含该分类下二级子目录里的文件
# 巨库的 search 也是这同一条接口，所以它用几年都不掉登录。
# --------------------------------------------------------------------------
SEARCH_PAGE = 1150       # 一页最多取这么多（limit=1150 实测照给，等于一把全拿）
SEARCH_PAGES = 3         # 最多翻 3 页：3450 条命中以上的结果本来就没人翻
SEARCH_GAP = 0.0         # 限速统一交给 _throttle()，翻页时不再额外等


def search_page(keyword, parent_id="", offset=0, limit=SEARCH_PAGE):
    """在当前目录子树里搜一次，返回 (rows, total)。

    字段口径与 list_page 一致，额外给一个 parent（结果所在目录的 cid）：
    文件夹的 parent 取 pid，文件的 parent 取 cid。
    """
    sess = _session_load()
    cookie = str(sess.get("cookie") or "")
    if not cookie:
        raise PanError("尚未登录 115 网盘，无法搜索")
    cid = (parent_id or "").strip() or "0"
    try:
        cid = str(int(cid))
    except (TypeError, ValueError):
        cid = "0"
    params = {"search_value": keyword, "cid": cid, "offset": int(offset),
              "limit": int(limit), "show_dir": 1}
    obj = _http(API_SEARCH, params=params, cookie=cookie, timeout=25)
    if not obj.get("state"):
        err = str(obj.get("error") or "")
        if _auth_err_of(obj)[0]:
            _on_auth_error(cookie, err, "/files/search")
        raise PanError("115 搜索失败：%s" % (err or "未知原因"))
    try:
        total = int(obj.get("count"))
    except (TypeError, ValueError):
        total = -1
    rows = []
    for it in (obj.get("data") or []):
        if not isinstance(it, dict):
            continue
        name = str(it.get("n") or it.get("file_name") or "").strip()
        if not name:
            continue
        sub = str(it.get("cid") or "").strip()
        fid = str(it.get("fid") or "").strip()
        pick = str(it.get("pc") or it.get("pick_code") or "").strip()
        is_dir = bool(sub) and not fid
        if is_dir:
            rows.append({"file_id": sub, "file_name": name, "is_folder": True,
                         "size": 0, "size_label": "", "pickcode": "",
                         "parent": str(it.get("pid") or "").strip()})
            continue
        rows.append({"file_id": pick or fid, "file_name": name, "is_folder": False,
                     "size": int(it.get("s") or 0),
                     "size_label": _size_label(it.get("s")),
                     "pickcode": pick, "parent": sub})
    return rows, total


def search_tree(keyword, parent_id="", cap=SEARCH_PAGE * SEARCH_PAGES):
    """在当前目录（含所有子目录）里搜，返回 (rows, total, truncated)。

    正常情况下就是一次请求：115 把整棵子树的命中一次给全（limit=1150）。
    只有命中超过一页才翻页，翻页之间歇 SEARCH_GAP 秒。
    """
    rows = []
    total = -1
    offset = 0
    pages = 0
    while pages < SEARCH_PAGES and len(rows) < cap:
        page_rows, cnt = search_page(keyword, parent_id, offset, SEARCH_PAGE)
        pages += 1
        if cnt >= 0:
            total = cnt
        rows.extend(page_rows)
        offset += len(page_rows)
        if not page_rows or (total >= 0 and offset >= total):
            break
        if len(rows) >= cap:
            break
        time.sleep(SEARCH_GAP)
    truncated = bool(total >= 0 and len(rows) < total)
    return rows[:cap], total, truncated


def juku_search(keyword):
    """巨库整数盘搜索（它的 user_search 只认关键词，忽略 cid、最多回 200 条）。

    插件没有自己的凭证时只能走这条路：结果不限于当前目录，调用方要如实说明。
    """
    obj = _call("/api/user_search", params={"provider": PROVIDER, "keyword": keyword},
                timeout=25)
    rows = []
    for f in (obj.get("files") or []):
        if not isinstance(f, dict):
            continue
        name = str(f.get("file_name") or "").strip()
        fid = str(f.get("file_id") or "").strip()
        if not name or not fid:
            continue
        rows.append({"file_id": fid, "file_name": name,
                     "is_folder": bool(f.get("is_folder")),
                     "size": int(f.get("size") or 0),
                     "size_label": f.get("size_label") or "", "pickcode": fid})
    return rows


def _hls_play(kind, cookie, file_name="", key=None):
    """大文件的在线播放兜底：/files/video 给一条 m3u8，交给 Kodi 播。

    115 的网页下载直链对「文件太大」会直接拒绝（msg_code 50028
    「文件大小超出限制，请使用115电脑端下载」），但**在线播放接口照样给源**。
    这条 m3u8 本身要 Cookie（不带就 403），切片（cpats01.115.com）却不需要，
    所以只把 Cookie 挂在播放列表这一条请求上：Kodi 的 URL 头选项
    ``url|Cookie=…&User-Agent=…`` 能带过去，且实测拖动进度条正常（3.23 修）。
    """
    last = ""
    for params in ({"pickcode": key}, {"pick_code": key}):
        try:
            obj = _http(API_VIDEO, params=params, cookie=cookie, timeout=15)
        except PanError as exc:
            last = str(exc)
            continue
        if not obj.get("state"):
            is_auth, err = _auth_err_of(obj)
            last = err or last
            print("[pan115] /files/video(%s) 拒绝：%s"
                  % (list(params)[0], (err or "无 error 字段")[:80]), file=sys.stderr)
            if _risk_err_of(obj)[0]:
                _note_risk(err)
                return None, "risk\0" + err
            if is_auth and _on_auth_error(cookie, err, "/files/video"):
                return None, "auth"
            continue
        hls = str(obj.get("video_url") or "").strip()
        if not hls:
            continue
        ua = str(obj.get("user_agent") or UA_WEB)
        return {"ok": True,
                "url": "%s|Cookie=%s&User-Agent=%s" % (
                    hls,
                    urllib.parse.quote(cookie, safe=""),
                    urllib.parse.quote(ua, safe="")),
                "name": obj.get("file_name") or file_name or "",
                "backend": MODE_LOCAL,
                "kind": "hls",
                "play_long": str(obj.get("play_long") or "")}, ""
    return None, last


def play_url(file_id, file_name=""):
    """本地登录时取直链（115 的 files/download，凭 Cookie 现签）。

    file_id 既可能是 pickcode（本地列目录给的），也可能是老的 fid；
    两种都试一次。大文件下载直链会被 115 拒（50028），再退到在线播放的
    m3u8；两条都不行才抛错，让调用方给出可读提示。
    """
    sess = _session_load()
    cookie = str(sess.get("cookie") or "")
    if not cookie:
        raise PanError("尚未登录 115 网盘，无法获取直链")
    last = ""
    for label, key in (("pickcode", {"pickcode": file_id}),
                       ("file_id", {"file_id": file_id})):
        # 同 /files：直链接口也只收 GET（POST 回 state=false）。GET 的返回是
        # 扁平结构（file_url 在最外层），老结构是 data.url，两种都认。（3.2 修）
        try:
            obj = _http(API_DOWNLOAD, params=key, cookie=cookie, timeout=15)
        except PanError as exc:
            last = str(exc)
            print("[pan115] /files/download(%s) 请求失败：%s" % (label, exc),
                  file=sys.stderr)
            continue
        if obj.get("state"):
            data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
            url = str(data.get("url") or obj.get("file_url") or "").strip()
            if url:
                # 直链原样返回：115 的下载 CDN 对「带 Cookie」的请求回
                #   {"status":403,"message":"no cookie value"}
                # 对裸请求回 "no cookie"，两边都不收 —— 现场（2026-12-06）
                # 证实它认的不是我们这份扫码 Cookie（音频因此 403）。
                # 这条实测过：裸链接在账号没被风控时能正常播，别画蛇添足挂 Cookie。
                return {"ok": True, "url": url,
                        "name": data.get("file_name") or obj.get("file_name") or file_name or "",
                        "backend": MODE_LOCAL, "kind": "file"}
        is_auth, err = _auth_err_of(obj)
        if err:
            last = err
        print("[pan115] /files/download(%s) 拒绝：%s（code=%s errNo=%s）"
              % (label, (err or "无 error 字段")[:80],
                 obj.get("code") or "?", obj.get("errNo") or obj.get("errno") or "?"),
              file=sys.stderr)
        # 风控（code 911「账号异常，请登录手机App验证激活」）：凭证是好的，
        # 只是 115 不给播放地址。必须报准，否则用户会以为掉线去反复扫码。
        if _risk_err_of(obj)[0]:
            _note_risk(err)
            raise PanError(_risk_hint(err))
        # 说「没登录」不等于凭证废了：先独立复验，确证失效才清（以前直接清，
        # 结果「一播放就掉线」，用户只能反复扫码）
        if is_auth and _on_auth_error(cookie, err, "/files/download"):
            raise PanError("115 登录已过期，请重新登录后再播放")
    # 下载直链拿不到（多半是「文件太大」/ 该接口拒绝）：走在线播放
    got, why = _hls_play("hls", cookie, file_name, str(file_id or "").strip())
    if got:
        return got
    if why.startswith("risk\0"):
        _note_risk(why[5:])
        raise PanError(_risk_hint(why[5:]))
    if why == "auth":
        raise PanError("115 登录已过期，请重新登录后再播放")
    if last:
        raise PanError("115 没给可播放地址：%s" % last[:80])
    raise PanError("115 没有返回可播放地址（文件可能已被移动或删除）")
