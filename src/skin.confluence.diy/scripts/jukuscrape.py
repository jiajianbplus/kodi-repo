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
jukuscrape.py - 把当前选中项交给「巨库」(plugin.video.juku) 批量入库

皮肤调用方式：
    RunScript(special://skin/scripts/jukuscrape.py)

行为：
    ListItem.IsFolder = true  -> 以 ListItem.FolderPath 为当前文件夹，
                                流式枚举：攒满 50 个文件立刻提交一批异步入库任务，
                                同时继续列目录；网盘/FUSE 被限 QPS 时无需等整棵树列完
    ListItem.IsFolder = false -> 当前单个文件，提交一条入库

实现说明：
    巨库插件本身是一个 Kodi 界面壳，真正的入库能力由它的本地 Go 守护进程
    (127.0.0.1:17654) 提供。本脚本直接调用守护进程的私有库导入接口：
      POST /api/private/import_link      对象 = 单条，数组 = 批量
      GET  /api/private/import_task      轮询异步任务进度
      GET  /api/private/libraries        列出可选私有库（订阅库只读，自动排除）
      POST /api/private/parse_name       让巨库自己解析片名/年份/季集
    本地/挂载路径（如 /storage/videos/CloudNAS/CloudDrive/115open/...）
    会转成 file:// 链接入库，已在 CoreELEC 21.3 + 巨库 0.81 实测通过。

网盘限流保护：
    115 官方对读取频率敏感（每秒不得超过 4 次）。所有触碰挂载盘的操作
    （列目录、stat、读 strm）统一走 FuseLimiter，默认 3.5 次/秒留余量。
    目录列举改用 os.scandir，只靠目录项扩展名判定视频，仅对可能需要
    下探的子目录做 stat，避免 xbmcvfs.listdir 对每个文件 stat 打满 QPS。
    另外，巨库在数组模式下会重新按文件名解析片名；对解析不可靠的文件，
    脚本会先查守护进程的 TMDB 代理补 tmdb_id，尽量不让疑难片落进暂存箱。

命令行自测（在 CoreELEC 上通过 SSH 执行，不进 Kodi）：
    python3 jukuscrape.py folder /storage/videos/CloudNAS/CloudDrive/115open/test --dry-run
    python3 jukuscrape.py file   /storage/videos/.../xxx.mkv --dry-run
    python3 jukuscrape.py folder <路径> --library <库ID>       # 真实提交
    python3 jukuscrape.py folder <路径> --batch 20 --depth 2   # 自定每批条数/递归深度
    python3 jukuscrape.py folder <路径> --qps 3 --dry-run      # 收紧网盘读取速率
"""

import os
import re
import sys
import json
import time
import traceback
import urllib.parse
import urllib.request
import urllib.error

# ---------------------------------------------------------------------------
# Kodi 模块：在 Kodi 内使用真实模块；在 SSH 命令行下用极简桩做自测
# ---------------------------------------------------------------------------
try:
    import xbmc
    import xbmcgui
    import xbmcvfs
    IN_KODI = True
except ImportError:
    IN_KODI = False

    class _FileStub(object):
        def __init__(self, path, mode="r"):
            self._f = open(path, mode.replace("b", "") + ("b" if "b" in mode else ""),
                           encoding=None if "b" in mode else "utf-8")

        def read(self, *a):
            return self._f.read(*a)

        def write(self, data):
            return self._f.write(data)

        def close(self):
            self._f.close()

    class _VfsStub(object):
        @staticmethod
        def listdir(path):
            # scandir 用目录项里的 d_type 判断，避免对挂载盘每个文件单独 stat
            dirs, files = [], []
            with os.scandir(path) as it:
                for entry in it:
                    try:
                        is_dir = entry.is_dir(follow_symlinks=False)
                    except OSError:
                        is_dir = False
                    (dirs if is_dir else files).append(entry.name)
            return dirs, files

        @staticmethod
        def exists(path):
            return os.path.exists(path)

        @staticmethod
        def mkdirs(path):
            os.makedirs(path, exist_ok=True)

        @staticmethod
        def translatePath(path):
            return path

        File = _FileStub

    class _MonitorStub(object):
        def abortRequested(self):
            return False

        def waitForAbort(self, sec):
            time.sleep(sec)
            return False

    class _XbmcStub(object):
        LOGDEBUG = 0
        LOGINFO = 1
        LOGWARNING = 2
        LOGERROR = 3
        Monitor = _MonitorStub

        @staticmethod
        def log(msg, level=1):
            print("[juku][%d] %s" % (level, msg))

        @staticmethod
        def getInfoLabel(label):
            return ""

        @staticmethod
        def getCondVisibility(cond):
            return False

        @staticmethod
        def executebuiltin(cmd):
            print("[juku] builtin:", cmd)

        @staticmethod
        def sleep(ms):
            time.sleep(ms / 1000.0)

    class _DialogStub(object):
        def ok(self, heading, text):
            print("[juku][OK] %s - %s" % (heading, text))

        def select(self, heading, options):
            print("[juku][SELECT] %s" % heading)
            for i, o in enumerate(options):
                print("   %d. %s" % (i, o))
            return 0

        def notification(self, heading, text, icon=None, ms=5000):
            print("[juku][NOTICE] %s - %s" % (heading, text))

        def yesno(self, heading, text):
            return True

    class _ProgressStub(object):
        def create(self, heading, text=""):
            print("[juku][PROGRESS] %s" % heading)

        def update(self, pct, heading="", text=""):
            print("[juku][PROGRESS] %d%% %s" % (pct, text))

        def close(self):
            pass

    class _GuiStub(object):
        NOTIFICATION_INFO = "info"
        NOTIFICATION_ERROR = "error"
        Dialog = _DialogStub
        DialogProgressBG = _ProgressStub

    xbmc = _XbmcStub()
    xbmcgui = _GuiStub()
    xbmcvfs = _VfsStub()

# ---------------------------------------------------------------------------
# 可配置区
# ---------------------------------------------------------------------------
DAEMON_BASE = "http://127.0.0.1:17654"   # 巨库守护进程（Kodi 本机回环）
FORCE_LIBRARY_ID = ""                     # 写死库 ID 可跳过选择，例如 "lib_a25fe3d70069"
BATCH_SIZE = 50                           # 攒满 N 个文件立刻提交一批（不用等整个目录列完）
MAX_DEPTH = 1                             # 文件夹递归深度：0=只当前层，1=含一层子目录（挂载盘别调太大）
MAX_FILES = 0                             # 单次最多文件数；0 = 不限，等 FUSE 全部列完
MIN_FILE_SIZE_MB = 0                      # 小于该值的文件跳过（0=不过滤，避免对网盘逐文件 stat）
ASYNC_IMPORT = True                       # 交给后台任务执行，界面不阻塞
MAX_INFLIGHT_TASKS = 3                    # 同时在跑的入库后台任务上限，避免把主站 QPS 打满
MAX_WAIT_SECONDS = 300                    # 扫描结束后等待剩余任务的最长时间
REQUEST_TIMEOUT = 20                      # 单次 HTTP 超时（秒）
CONFIG_FILE = "special://userdata/addon_data/skin.confluence.diy/jukuscrape.json"

# 网盘/FUSE 限流：115 官方对读取频率敏感，每秒不得超过 4 次。
# 默认 3.5 次/秒留安全余量；--qps 4 可贴上限，--qps 0 关闭限速（仅限本地磁盘自测）。
FUSE_MAX_QPS = 3.5
FUSE_ENTRIES_PER_TICK = 20                # 一层目录每 20 个条目补一次配额，防止大目录内部 readdir 打满

# 片名解析兜底：数组批量模式下，巨库会忽略单条 title、重新按文件名解析，
# 解析不出的会回退成父目录名/alt_title（例如「待看」「Exe」）而丢进暂存箱。
# 对此类文件先查守护进程的 TMDB 代理拿 tmdb_id，带 ID 提交即可 100% 精准入库。
TMDB_LOOKUP_ENABLED = True
TMDB_LOOKUP_MIN_INTERVAL = 0.25           # 主站查询间隔（秒），别把主站 QPS 打满
TMDB_LOOKUP_MAX_PER_BATCH = 25            # 每批最多补全条数（全英文片名的目录可再调大）


VIDEO_EXTS = {
    ".mkv", ".mp4", ".avi", ".iso", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
    ".rmvb", ".rm", ".mpg", ".mpeg", ".vob", ".m4v", ".webm", ".strm",
    ".m3u8", ".mpd", ".bdmv", ".mk3d", ".divx", ".3gp",
}
SKIP_NAME_PARTS = ("sample", "trailer", "预告", "花絮", "样片", "-trailer")
SKIP_DIR_NAMES = {"@eaDir", "#recycle", ".@__thumb", "CERTIFICATE", "BDMV", "backup"}

# 本地路径 -> 入库链接。留空表示使用 file:// + URL 编码后的绝对路径。
# 如需改为其它形态，可写成模板，例如 "http://192.168.66.176:8080/vfs/{path}"。
LOCAL_URL_TEMPLATE = ""

# ---------------------------------------------------------------------------
# 日志（沿用皮肤脚本的脱敏习惯）
# ---------------------------------------------------------------------------
try:
    from logmask import sanitize_credentials
except Exception:
    def sanitize_credentials(text):
        return text


def log(msg, level=xbmc.LOGINFO):
    try:
        xbmc.log("[JukuScrape] " + sanitize_credentials(str(msg)), level)
    except Exception:
        pass


def notify(heading, text, is_error=False, ms=5000):
    try:
        icon = xbmcgui.NOTIFICATION_ERROR if is_error else xbmcgui.NOTIFICATION_INFO
        xbmcgui.Dialog().notification(heading, text, icon, ms)
    except Exception:
        log("%s - %s" % (heading, text))
    log("%s - %s" % (heading, text), xbmc.LOGERROR if is_error else xbmc.LOGINFO)


# ---------------------------------------------------------------------------
# 网盘/FUSE 限速器：所有可能打到挂载盘的系统调用都必须先过这里
# 固定最小间隔保证任意 1 秒窗口内的调用次数不超过 QPS 上限。
# ---------------------------------------------------------------------------
class FuseLimiter(object):
    def __init__(self, qps):
        self.qps = float(qps or 0)
        self.interval = 1.0 / self.qps if self.qps > 0 else 0.0
        self.last = 0.0
        self.calls = 0

    def wait(self, cost=1.0):
        if self.interval <= 0:
            return
        now = time.time()
        target = self.last + self.interval * cost
        if target > now:
            time.sleep(target - now)
        self.last = time.time()
        self.calls += cost


_LIMITER = {"obj": FuseLimiter(FUSE_MAX_QPS)}


def set_fuse_qps(qps):
    _LIMITER["obj"] = FuseLimiter(qps)
    log("FUSE 限速设为 %s 次/秒" % (qps if qps else "不限"))


def fuse_gate(cost=1.0):
    """取一个配额；会按限速阻塞，直到可以安全访问挂载盘。"""
    _LIMITER["obj"].wait(cost)


# ---------------------------------------------------------------------------
# HTTP（绕过系统代理，避免 127.0.0.1 被代理拦截）
# ---------------------------------------------------------------------------
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(method, path, body=None, timeout=REQUEST_TIMEOUT):
    url = DAEMON_BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "JukuScrape/1.0"})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8", "replace"))
        except Exception:
            return {"success": False, "error": "HTTP %s" % e.code}
    except Exception as e:
        return {"success": False, "error": str(e)}


def daemon_ready():
    r = http_json("GET", "/api/private/libraries", timeout=5)
    if r.get("success"):
        return True
    # 端口不通时尝试拉起插件（插件启动会拉起守护进程）
    if IN_KODI:
        notify("巨库入库", "守护进程未就绪，正在拉起巨库插件…")
        xbmc.executebuiltin("RunPlugin(plugin://plugin.video.juku/)")
        for _ in range(12):
            xbmc.sleep(1000)
            r = http_json("GET", "/api/private/libraries", timeout=5)
            if r.get("success"):
                return True
    return False


# ---------------------------------------------------------------------------
# 当前 ListItem
# ---------------------------------------------------------------------------
def info(label):
    try:
        return (xbmc.getInfoLabel(label) or "").strip()
    except Exception:
        return ""


def window_hint():
    """autotmdb.py 菜单启动时写入的当前项（防止弹出菜单后 ListItem 上下文丢失）。"""
    try:
        w = xbmcgui.Window(10000)
        p = w.getProperty("jukuscrape_path") or ""
        if p:
            flag = w.getProperty("jukuscrape_isfolder") or ""
            w.setProperty("jukuscrape_path", "")
            w.setProperty("jukuscrape_isfolder", "")
            return p, flag
    except Exception:
        pass
    return "", ""


def get_current_item():
    """返回 (是否文件夹, 路径)。优先严格按题意使用 ListItem.FolderPath。"""
    is_folder = False
    try:
        is_folder = bool(xbmc.getCondVisibility("ListItem.IsFolder"))
    except Exception:
        is_folder = info("ListItem.IsFolder").lower() in ("true", "1", "yes")

    hint_path, hint_flag = window_hint()
    if hint_path:
        if hint_flag in ("1", "0"):
            is_folder = (hint_flag == "1")
        log("使用菜单传入的当前项: is_folder=%s, path=%s" % (is_folder, hint_path))
        return is_folder, hint_path

    if is_folder:
        path = info("ListItem.FolderPath") or info("ListItem.Path") or info("ListItem.FileNameAndPath")
    else:
        # 单文件：优先完整文件路径；该皮肤下单文件时 FolderPath 也常是完整路径
        path = (info("ListItem.FileNameAndPath") or info("ListItem.FolderPath")
                or os.path.join(info("ListItem.Path"), info("ListItem.FileName")))
    return is_folder, path


# ---------------------------------------------------------------------------
# 文件枚举
# ---------------------------------------------------------------------------
def normalize_dir(path):
    if not path:
        return path
    path = path.replace("\\", "/")
    if not path.endswith("/"):
        path += "/"
    return path


def is_video(name):
    lower = name.lower()
    if any(k in lower for k in SKIP_NAME_PARTS):
        return False
    return os.path.splitext(name)[1].lower() in VIDEO_EXTS


def is_local_fs_path(path):
    """判断能否直接用 os.scandir（Kodi 虚拟路径必须走 xbmcvfs）。"""
    if "://" not in path:
        return True
    return path.lower().startswith("file://")


def list_directory(path):
    """返回 (dirs, files)，全程受 FUSE 限速器约束。

    关键：xbmcvfs.listdir 会对目录里每个文件做一次 stat，一层 100 个文件
    就是 100 次网盘请求，必然触发 115 限流。这里改用 os.scandir，靠目录项
    一次性拿名字，只有「没有视频扩展名、可能需要下探」的条目才 stat，
    把每层请求数从 O(文件数) 降到 O(子目录数)+1。
    """
    path = normalize_dir(path)
    if not is_local_fs_path(path):
        fuse_gate()
        try:
            dirs, files = xbmcvfs.listdir(path)
            return list(dirs), list(files)
        except Exception as e:
            log("列举目录失败 %s: %s" % (path, e), xbmc.LOGWARNING)
            return [], []

    local = path
    if path.lower().startswith("file://"):
        local = urllib.parse.unquote(urllib.parse.urlparse(path).path)
    fuse_gate()                                # opendir + 首批 readdir
    dirs, files = [], []
    try:
        with os.scandir(local) as it:
            for idx, entry in enumerate(it):
                name = entry.name
                if os.path.splitext(name)[1].lower() in VIDEO_EXTS:
                    # 扩展名已确定是视频，不做 stat；is_video 的预告片过滤留给上层
                    files.append(name)
                elif not name.startswith(".") and name not in SKIP_DIR_NAMES:
                    fuse_gate()                # 仅对可能递归的条目做一次 stat
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            dirs.append(name)
                    except OSError:
                        pass
                if (idx + 1) % FUSE_ENTRIES_PER_TICK == 0:
                    fuse_gate()                # 大目录内部分批计入配额
        return dirs, files
    except (OSError, AttributeError) as e:
        log("scandir 失败，回退 Kodi VFS %s: %s" % (path, e), xbmc.LOGWARNING)
        fuse_gate()
        try:
            dirs, files = xbmcvfs.listdir(path)
            return list(dirs), list(files)
        except Exception as e2:
            log("列举目录失败 %s: %s" % (path, e2), xbmc.LOGWARNING)
            return [], []


def iter_video_files(folder_path, max_depth=MAX_DEPTH, on_dir=None):
    """惰性递归：每列出一层目录就产出文件，不等整棵目录树被 FUSE 列完。

    网盘/FUSE 限制 QPS 时，单个列目录可能要等很久。生成器让调用方在
    第一批文件到手后就能开始入库，列目录与入库并行推进。
    on_dir(cur, count) 会在每次列目录阻塞前回调，用于刷新进度提示。
    """
    count = 0

    def walk(cur, depth):
        nonlocal count
        if on_dir:
            try:
                on_dir(cur, count)
            except Exception:
                pass
        dirs, files = list_directory(cur)
        for name in sorted(files):
            if not is_video(name) or name.startswith("."):
                continue
            full = os.path.join(normalize_dir(cur), name)
            if MIN_FILE_SIZE_MB > 0:
                fuse_gate()                    # getsize 也是一次网盘 stat
                try:
                    if os.path.getsize(full) < MIN_FILE_SIZE_MB * 1024 * 1024:
                        continue
                except Exception:
                    pass
            count += 1
            yield full
            if MAX_FILES and count >= MAX_FILES:
                return
        if depth > 0:
            for name in sorted(dirs):
                if name.startswith(".") or name in SKIP_DIR_NAMES:
                    continue
                yield from walk(os.path.join(normalize_dir(cur), name), depth - 1)
                if MAX_FILES and count >= MAX_FILES:
                    return

    yield from walk(folder_path, max_depth)


def collect_files(folder_path, max_depth=MAX_DEPTH):
    """一次性收集（仅在需要完整列表时使用；主流程走 iter_video_files 流式）。"""
    return list(iter_video_files(folder_path, max_depth))


def read_strm(path):
    fuse_gate()                                # 读 .strm 内容同样是网盘读取
    try:
        f = xbmcvfs.File(path, "r")
        content = f.read()
        f.close()
        if isinstance(content, bytes):
            content = content.decode("utf-8", "replace")
        return content.strip().splitlines()[0].strip() if content.strip() else ""
    except Exception as e:
        log("读取 strm 失败 %s: %s" % (path, e), xbmc.LOGWARNING)
        return ""


def build_url(path):
    """把 Kodi 路径转成巨库可入库的播放链接。"""
    if path.lower().endswith(".strm"):
        inner = read_strm(path)
        if inner:
            return inner
    if path.startswith(("http://", "https://", "magnet:", "ed2k://",
                        "user_pan://", "plugin://", "ftp://", "smb://", "nfs://", "dav://")):
        return path
    p = path.replace("\\", "/")
    if LOCAL_URL_TEMPLATE:
        return LOCAL_URL_TEMPLATE.format(path=p, name=os.path.basename(p))
    # 实测：巨库会把 file:// 存成 http 类型播放链接
    return "file://" + urllib.parse.quote(p, safe="/:@")


# ---------------------------------------------------------------------------
# 元数据：巨库自带 parse_name + 本地提取 tmdbid
# ---------------------------------------------------------------------------
RE_TMDB = re.compile(r"\{\s*tmdbid\s*[-=:]?\s*(\d+)\s*\}", re.IGNORECASE)
RE_YEAR_FALLBACK = re.compile(r"(?<!\d)(19\d{2}|20\d{2})(?!\d)")


def extract_tmdb_id(*texts):
    for t in texts:
        if not t:
            continue
        m = RE_TMDB.search(t)
        if m:
            return int(m.group(1))
    return 0


def clean_title(name):
    """文件名兜底清洗（parse_name 失败或回退成父目录名时使用）。"""
    raw = os.path.splitext(os.path.basename(name))[0]
    base = re.sub(r"\{[^}]*\}", " ", raw)
    # 年份之后基本都是画质、音轨、发布组，直接截断能显著提高匹配率
    m = RE_YEAR_FALLBACK.search(base)
    if m and m.start() >= 2:
        base = base[:m.start()]
    base = re.sub(r"[\[\(【]\s*$", " ", base)   # 截断后残留的半个左括号
    base = re.sub(r"[\[\(][^\]\)]*[\]\)]", " ", base)
    base = re.sub(r"(?i)\bS\d{1,2}E\d{1,3}\b", " ", base)
    base = re.sub(r"(?i)\b(2160p|1080p|720p|4k|8k|hdr10?|dolby|vision|bluray|remux|"
                  r"web-?dl|x26[45]|h26[45]|hevc|avc|dts|atmos|truehd|aac|flac)\b", " ", base)
    base = RE_YEAR_FALLBACK.sub(" ", base)
    base = re.sub(r"[@＠][^\s.]+", " ", base)
    base = base.replace(".", " ").replace("_", " ").replace("-", " ")
    base = re.sub(r"\s+", " ", base).strip()
    if not base:
        # 纯方括号命名的中文片（如 [惊声尖笑6][美版UHD原盘]…），取第一段
        m = re.search(r"[\[【]([^\]】]+)[\]】]", raw)
        if m:
            base = m.group(1).strip()
    return base


_TMDB_LAST = [0.0]


def norm_title_key(s):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", (s or "").lower())


def lookup_tmdb_id(title, year, is_tv=False):
    """向守护进程的 TMDB 代理要一个精准 ID；失败或不敢确认时返回 0。

    只接受「标题归一化后完全一致 + 年份一致」的结果，避免把疑难片
    错配成别的电影。这里是访问本地守护进程，不占 FUSE 配额。
    """
    if not TMDB_LOOKUP_ENABLED or not title:
        return 0
    now = time.time()
    gap = TMDB_LOOKUP_MIN_INTERVAL - (now - _TMDB_LAST[0])
    if gap > 0:
        time.sleep(gap)
    _TMDB_LAST[0] = time.time()
    params = {"query": title}
    if year:
        params["year"] = year
    r = http_json("GET", "/api/tmdb/search?" + urllib.parse.urlencode(params), timeout=12)
    results = ((r.get("data") or {}).get("results") or []) if isinstance(r, dict) else []
    if not isinstance(results, list):
        return 0
    key = norm_title_key(title)
    want = "tv" if is_tv else "movie"
    for m in results:
        if not isinstance(m, dict):
            continue
        media = str(m.get("media_type") or "").lower()
        if media and media != want:
            continue
        names = {norm_title_key(m.get(k)) for k in
                 ("title", "original_title", "name", "original_name")}
        if key and key not in names:
            continue
        date = str(m.get("release_date") or m.get("first_air_date") or "")
        if year and date[:4] and date[:4] != str(year):
            continue
        tid = int(m.get("id") or 0)
        if tid:
            log("TMDB 补全: %s (%s) -> %d" % (title, year or "-", tid))
            return tid
    return 0


def parse_names(entries):
    """entries: [(file_path, file_name, parent_folder_name)] -> 解析结果列表"""
    items = [{"fileName": fn, "parentFolderName": pfn} for _, fn, pfn in entries]
    r = http_json("POST", "/api/private/parse_name",
                  {"items": items, "fileNames": [it["fileName"] for it in items]}, timeout=15)
    data = r.get("data") if r.get("success") else None
    if not isinstance(data, list):
        log("parse_name 不可用，改用本地解析: %s" % r.get("error"), xbmc.LOGWARNING)
        return [{} for _ in entries]
    return data


def build_payloads(file_paths, library_id, async_import=False):
    """把文件列表转成 import_link 的 payload 列表。"""
    entries = []
    for p in file_paths:
        name = os.path.basename(p.rstrip("/"))
        parent = os.path.basename(os.path.dirname(p.rstrip("/")))
        entries.append((p, name, parent))

    parsed = parse_names(entries) if entries else []
    payloads = []
    lookups = 0
    for i, (p, name, parent) in enumerate(entries):
        ext = parsed[i] if i < len(parsed) and isinstance(parsed[i], dict) else {}
        parsed_title = (ext.get("title") or "").strip()
        # parse_name 识别不出片名时会回退成父目录名（例如「待看」），
        # 必须改用文件名清洗结果，否则会把目录名当片名，最终丢进待确认暂存箱
        title_reliable = bool(parsed_title) and parsed_title != parent and len(parsed_title) >= 2
        title = parsed_title if title_reliable else clean_title(name)
        year = str(ext.get("year") or "").strip()
        if not year:
            m = RE_YEAR_FALLBACK.search(name) or RE_YEAR_FALLBACK.search(parent)
            year = m.group(1) if m else ""
        tmdb_id = extract_tmdb_id(name, parent, title)
        season = int(ext.get("season") or 0)
        episode = int(ext.get("episode") or 0)
        is_tv = episode > 0 or season > 0 or bool(re.search(r"(?i)\bS\d{1,2}E\d{1,3}\b|第\s*\d+\s*集", name))

        # 巨库在数组批量模式下会忽略 title、重新按文件名解析；片名不可靠时
        # 补一个精准 tmdb_id 才能避免被塞进待确认暂存箱。
        if (TMDB_LOOKUP_ENABLED and not title_reliable and not tmdb_id
                and title and lookups < TMDB_LOOKUP_MAX_PER_BATCH):
            lookups += 1
            found = lookup_tmdb_id(title, year, is_tv)
            if found:
                tmdb_id = found

        item = {
            "library_id": library_id,
            "url": build_url(p),
            "file_name": name,
            "parent_folder_name": parent,
            "skip_exists_link": 1,
            "type_id": 2 if is_tv else 1,
        }
        # 始终显式提交 title：留空会让巨库回退到 parent_folder_name，
        # 而 parent_folder_name 只是「待看」之类的分类目录名，不是片名
        if title:
            item["title"] = title
        if tmdb_id:
            item["tmdb_id"] = tmdb_id          # 精准命中，强烈建议文件名带 {tmdbid=xxxx}
        if year:
            item["year"] = year
        if ext.get("imdb_id"):
            item["imdb"] = ext["imdb_id"]
        if ext.get("remark"):
            item["remark"] = str(ext["remark"])[:80]
        if is_tv:
            item["season"] = season or 1
            item["episode"] = episode or 1
        if MIN_FILE_SIZE_MB:
            item["min_file_size_mb"] = MIN_FILE_SIZE_MB
        # 强制异步：提交后立刻拿 task_id 返回，不阻塞后续 FUSE 列目录
        if async_import:
            item["async"] = True
        payloads.append(item)
    return payloads


# ---------------------------------------------------------------------------
# 目标私有库
# ---------------------------------------------------------------------------
def load_saved_library():
    try:
        path = xbmcvfs.translatePath(CONFIG_FILE)
        f = xbmcvfs.File(path, "r")
        raw = f.read()
        f.close()
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", "replace")
        return (json.loads(raw) or {}).get("library_id", "")
    except Exception:
        return ""


def save_library(lib_id):
    try:
        path = xbmcvfs.translatePath(CONFIG_FILE)
        folder = os.path.dirname(path)
        if folder and not xbmcvfs.exists(folder):
            xbmcvfs.mkdirs(folder)
        f = xbmcvfs.File(path, "w")
        f.write(json.dumps({"library_id": lib_id}, ensure_ascii=False))
        f.close()
    except Exception as e:
        log("保存库选择失败: %s" % e, xbmc.LOGWARNING)


def choose_library():
    r = http_json("GET", "/api/private/libraries", timeout=10)
    libs = r.get("data") if r.get("success") else None
    if not isinstance(libs, list):
        notify("巨库入库", "读取私有库失败: %s" % r.get("error"), True)
        return ""
    # share_type == 2 为持续更新型订阅库，只读，不可导入
    writable = [l for l in libs if l.get("share_type") != 2]
    if not writable:
        notify("巨库入库", "没有可写的私有库（订阅库只读），请先在巨库里新建自建库", True)
        return ""
    if FORCE_LIBRARY_ID:
        return FORCE_LIBRARY_ID
    saved = load_saved_library()
    for l in writable:
        if l.get("id") == saved:
            return saved
    if len(writable) == 1:
        lib_id = writable[0].get("id", "")
        save_library(lib_id)
        return lib_id
    names = ["%s  (%s 部)" % (l.get("name", "未命名"), l.get("item_count", 0)) for l in writable]
    sel = xbmcgui.Dialog().select("选择要入库的巨库私有媒体库", names)
    if sel < 0:
        return ""
    lib_id = writable[sel].get("id", "")
    save_library(lib_id)
    return lib_id


# ---------------------------------------------------------------------------
# 提交与进度
# ---------------------------------------------------------------------------
def chunks(seq, size):
    for i in range(0, len(seq), size):
        yield seq[i:i + size]


def is_ok_response(r):
    """后端幂等返回 action=skipped 时不带 success 字段，但属于正常结果。"""
    if r.get("success"):
        return True
    return r.get("action") in ("skipped", "merged", "added", "batch_added")


def post_import(body, task_ids, sync_results, errors, tag=""):
    """提交一批（数组）或一条（对象），把响应归类到任务/同步结果/错误。"""
    r = http_json("POST", "/api/private/import_link", body, timeout=30)
    if r.get("task_id"):
        task_ids.append(r["task_id"])
    elif is_ok_response(r):
        sync_results.append(r)
    else:
        errors.append(r.get("error") or r.get("message") or "提交失败")
    n = len(body) if isinstance(body, list) else 1
    log("%s 提交 %d 条 -> %s" % (tag, n, json.dumps(r, ensure_ascii=False)[:300]))
    return r


def poll_once(pending, done):
    """非阻塞检查一轮在途任务；已完成的结果移入 done，返回仍在进行中的任务。"""
    still, pct, stage = [], 0, ""
    for tid in pending:
        st = http_json("GET", "/api/private/import_task?task_id=" +
                       urllib.parse.quote(str(tid)), timeout=8)
        status = st.get("status") or ""
        p = st.get("progress") or {}
        if status in ("completed", "failed", "canceled") or (not st.get("success") and st.get("error")):
            done.append(st)
            log("任务 %s 结束: %s" % (tid, json.dumps(st.get("result"), ensure_ascii=False)[:300]))
        else:
            still.append(tid)
            pct = max(pct, int(p.get("percent") or 0))
            stage = str(p.get("stage") or status)
    return still, pct, stage


def stream_folder(path, lib_id, depth, dry_run, progress, monitor, batch_size=BATCH_SIZE):
    """边列目录边入库：攒满 BATCH_SIZE 立即提交一批异步任务，然后继续列 FUSE。

    返回 (task_ids, sync_results, errors, scanned, batches)
    """
    task_ids, sync_results, errors = [], [], []
    buf, examples = [], []
    scanned = 0
    batches = 0

    def on_dir(cur, count):
        qps = _LIMITER["obj"].qps
        progress.update(min(45, batches * 3), "巨库入库",
                        "正在列目录 …%s ｜已发现 %d 个 / 已提交 %d 批 ｜限速 %s 次/秒" %
                        (str(cur)[-40:], count, batches, qps or "不限"))

    def flush():
        nonlocal buf, batches
        if not buf:
            return
        batch_paths, buf = buf, []
        if dry_run:
            if len(examples) < 5:
                examples.extend(batch_paths[:5 - len(examples)])
            batches += 1
            return
        # 在途任务达到上限时先回收已完成的，避免同时压太多批次到主站
        while len(task_ids) >= MAX_INFLIGHT_TASKS and not monitor.abortRequested():
            still, _, _ = poll_once(task_ids, sync_results)
            task_ids[:] = still
            if len(task_ids) >= MAX_INFLIGHT_TASKS:
                monitor.waitForAbort(1.0)
        payloads = build_payloads(batch_paths, lib_id, async_import=True)
        post_import(payloads, task_ids, sync_results, errors,
                    "第%d批" % (batches + 1))
        batches += 1
        progress.update(min(45, batches * 3), "巨库入库",
                        "已提交第 %d 批（累计 %d 个文件）｜在途任务 %d" %
                        (batches, scanned, len(task_ids)))
        if batches == 1 or batches % 5 == 0:
            notify("巨库入库", "已提交第 %d 批（累计 %d 个文件）" % (batches, scanned), ms=2500)

    for p in iter_video_files(path, depth, on_dir=on_dir):
        if monitor.abortRequested():
            break
        scanned += 1
        buf.append(p)
        if len(buf) >= batch_size:
            flush()
    flush()

    if dry_run:
        log("=== DRY RUN：共 %d 个视频文件，将分 %d 批提交（每批 %d），未提交 ===" %
            (scanned, batches, batch_size))
        try:
            for item in build_payloads(examples[:5], lib_id):
                log("   " + json.dumps(item, ensure_ascii=False))
        except Exception as e:
            log("生成演练示例失败: %s" % e, xbmc.LOGWARNING)
    else:
        log("目录扫描结束：%d 个文件，%d 批，在途任务 %d 个" %
            (scanned, batches, len(task_ids)))
    return task_ids, sync_results, errors, scanned, batches


def summarize(results):
    """逐条按 action 归类。

    巨库后端把「该链接已导入，无需再次导入」的 skipped 项算进顶层 failed，
    重复导入整个目录时就会误报成「失败 14」。这里以 items 明细为准，
    skipped 单独计为「已存在跳过」，不算失败。
    """
    s = {"added": 0, "merged": 0, "unmatched": 0, "failed": 0,
         "total": 0, "skipped": 0, "messages": []}
    for r in results:
        res = r.get("result") if isinstance(r.get("result"), dict) else r
        if not isinstance(res, dict):
            continue
        items = res.get("items")
        if isinstance(items, list) and items:
            s["total"] += len(items)
            for it in items:
                if not isinstance(it, dict):
                    continue
                action = str(it.get("action") or "").lower()
                msg = str(it.get("message") or "")
                if action == "skipped" or "已导入" in msg or "无需再次导入" in msg:
                    s["skipped"] += 1
                elif action in ("added", "merged", "unmatched"):
                    s[action] += 1
                elif action in ("failed", "error") or it.get("success") is False:
                    s["failed"] += 1
                else:
                    s["added"] += 1
        else:
            # 无明细（如单文件同步返回）：把顶层 skipped 从 failed 里剥离
            top_skipped = int(res.get("skipped") or 0)
            if str(res.get("action") or "").lower() == "skipped":
                top_skipped += 1
            s["skipped"] += top_skipped
            for k in ("added", "merged", "unmatched", "total"):
                s[k] += int(res.get(k) or 0)
            s["failed"] += max(0, int(res.get("failed") or 0) - top_skipped)
        if res.get("message"):
            s["messages"].append(str(res["message"]))
    return s


def poll_tasks(task_ids, sync_results, progress=None):
    """等待剩余后台任务完成。传入外部进度条时复用（流式扫描阶段已经在显示）。"""
    monitor = xbmc.Monitor()
    own_progress = progress is None
    if own_progress:
        progress = xbmcgui.DialogProgressBG()
        progress.create("巨库入库", "正在批量匹配入库…")
    pending = list(task_ids)
    done = list(sync_results)
    start = time.time()
    try:
        while pending and time.time() - start < MAX_WAIT_SECONDS:
            if monitor.abortRequested():
                break
            pending, pct, stage = poll_once(pending, done)
            if pending:
                progress.update(50 + min(45, pct // 2), "巨库入库",
                                "入库 %d%% ｜待完成 %d 批 ｜ %s" % (pct, len(pending), stage))
                monitor.waitForAbort(1.0)
        if pending:
            log("任务轮询超时，仍有 %d 个任务在后台运行" % len(pending), xbmc.LOGWARNING)
        progress.update(100, "巨库入库", "处理完成")
        xbmc.sleep(600)
    finally:
        if own_progress:
            progress.close()
    return done, pending


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def parse_args(argv):
    mode, path, dry_run, lib_id, depth, batch_size, qps = (None, "", False, FORCE_LIBRARY_ID,
                                                            MAX_DEPTH, BATCH_SIZE, FUSE_MAX_QPS)
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("folder", "file") and i + 1 < len(argv):
            mode, path = a, argv[i + 1]
            i += 2
            continue
        if a == "--library" and i + 1 < len(argv):
            lib_id = argv[i + 1]
            i += 2
            continue
        if a == "--depth" and i + 1 < len(argv):
            try:
                depth = int(argv[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        if a == "--batch" and i + 1 < len(argv):
            try:
                v = int(argv[i + 1])
                if v > 0:
                    batch_size = v
            except ValueError:
                pass
            i += 2
            continue
        if a == "--qps" and i + 1 < len(argv):
            try:
                qps = float(argv[i + 1])
                if qps < 0:
                    qps = 0
            except ValueError:
                pass
            i += 2
            continue
        if a == "--dry-run":
            dry_run = True
        i += 1
    return mode, path, dry_run, lib_id, depth, batch_size, qps


def main():
    mode, arg_path, dry_run, arg_lib, depth, batch_size, qps = parse_args(sys.argv[1:])
    if qps != FUSE_MAX_QPS:
        set_fuse_qps(qps)

    if mode:                                  # 命令行显式指定（自测/皮肤带参调用）
        is_folder = (mode == "folder")
        path = arg_path
    else:                                     # 正常皮肤调用：读当前 ListItem
        is_folder, path = get_current_item()
        if not path:
            notify("巨库入库", "无法获取当前选中项路径，请在视频列表里选中文件或文件夹", True)
            return

    log("ListItem.IsFolder=%s, path=%s" % (is_folder, path))

    if not daemon_ready():
        notify("巨库入库", "巨库守护进程(17654)未就绪，请先打开一次巨库插件", True, 8000)
        return

    lib_id = arg_lib or FORCE_LIBRARY_ID
    if not lib_id:
        lib_id = choose_library()
    if not lib_id:
        return

    progress = None
    if is_folder:
        # 流式入库：FUSE 每列完一层目录就攒批提交，不等整棵目录树列完
        progress = xbmcgui.DialogProgressBG()
        progress.create("巨库入库", "正在扫描目录（网盘列目录可能较慢）…")
        task_ids, sync_results, errors, scanned, batches = stream_folder(
            path, lib_id, depth, dry_run, progress, xbmc.Monitor(), batch_size)
        if dry_run:
            progress.close()
            notify("巨库入库（演练）",
                   "共 %d 个文件，将分 %d 批（每批 %d）提交" % (scanned, batches, batch_size))
            return
        if not scanned:
            progress.close()
            notify("巨库入库", "该文件夹内未找到视频文件: %s" % path, True, 8000)
            return
    else:
        payloads = build_payloads([path], lib_id, ASYNC_IMPORT)
        if not payloads:
            notify("巨库入库", "没有可提交的文件", True)
            return
        if dry_run:
            log("=== DRY RUN，单文件 1 条，未提交 ===")
            log(json.dumps(payloads[0], ensure_ascii=False))
            notify("巨库入库（演练）", "单文件 1 条，详见日志")
            return
        notify("巨库入库", "正在提交 1 个文件…")
        task_ids, sync_results, errors = [], [], []
        post_import(payloads[0], task_ids, sync_results, errors, "单文件")

    if not task_ids and not sync_results:
        if progress:
            progress.close()
        notify("巨库入库", "提交失败: " + "; ".join(errors[:2]), True, 8000)
        return

    done, pending = poll_tasks(task_ids, sync_results, progress)
    if progress:
        progress.close()
    s = summarize(done)
    parts = []
    if s["added"]:
        parts.append("新增 %d" % s["added"])
    if s["merged"]:
        parts.append("合并 %d" % s["merged"])
    if s["unmatched"]:
        parts.append("待确认 %d（已进暂存箱）" % s["unmatched"])
    if s["failed"]:
        parts.append("失败 %d" % s["failed"])
    if s["skipped"]:
        parts.append("已存在跳过 %d" % s["skipped"])
    if pending:
        parts.append("后台仍在运行 %d 个任务" % len(pending))
    msg = "、".join(parts) if parts else (s["messages"][-1] if s["messages"] else "已提交")
    if errors:
        msg += "；错误: " + "; ".join(errors[:2])
    log("入库完成: %s" % msg)
    xbmcgui.Dialog().ok("巨库入库完成", msg)


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("脚本异常: %s\n%s" % (e, traceback.format_exc()), xbmc.LOGERROR)
        try:
            notify("巨库入库", "脚本异常: %s" % e, True, 8000)
        except Exception:
            pass
