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
jukuposter.py —— autotmdb.py 入库后，调用「巨库主站元数据大库」批量匹配并下图

调用时机
    autotmdb.py 按原有逻辑「选择类别 -> 本地挂载路径写进 Kodi 库 -> UpdateLibrary」，
    由 Kodi 的 TMDB scraper 完成识别，于是 Kodi 库里已经有了**标准片名 + 年份 +
    TMDB/IMDB ID**。本脚本在前三个刮削选项结束后自动运行，接管后面这段：

        标准片名/年份/ID  ->  巨库插件内部批量匹配接口  ->  主站元数据大库
                          ->  主站记录的图片地址  ->  巨库加速代理下图
                          ->  写入本地 Kodi 数据库(art 表 / movie.c08,c20)

为什么不是"读巨库本地缓存"
    /storage/.kodi/userdata/addon_data/plugin.video.juku/juku.db 只是私有库导入时
    顺带落下的本地缓存，覆盖不全。真正的元数据大库在巨库主站，插件内部用它来做
    批量匹配（Go daemon 的 BatchMatchPipeline：tmdb_id 精准命中、标题/别名匹配、
    年份与类型冲突校验、父目录 pass2 兜底、session 自动续期）。本脚本直接复用这条
    内部逻辑：POST /api/mv/videos/batch-match，由 daemon 转发主站大库并返回中文
    元数据 + 主站图床海报 pic + 背景图 backdropPath。真机实测 56 部电影一次请求
    3.63 秒全部命中（55 个按 TMDB ID 精准命中，1 个按标题命中）。

匹配策略（ID 优先）
    Kodi scraper 写入的 uniqueid 里，tmdb / imdb ID 才是影片的唯一键。
    1) 阶段 A：有 TMDB ID 的条目直接带 ID 提交主站大库，只要返回
       matchType=tmdb_id 且 ID 一致就采用，不做片名/年份校验 —— 真机实测
       「片名故意写错 + tmdb_id=603」主站依然返回正确的《黑客帝国》，
       此时片名不符恰恰说明 Kodi 的片名被 scraper 认错了，不该反过来拒绝主站。
       只有 IMDB ID 的条目先用 daemon 的 TMDB 反查接口换成 TMDB ID 再进阶段 A。
    2) 阶段 B：仅当两个 ID 都没成功找到影片（无 ID、ID 未命中、主站返回
       matchType 不是 ID 命中）时，才丢掉 ID 用「标准片名 + 年份」重新查大库。
       这一轮保留片名/年份/类型校验，因为主站按标题匹配时不校验年份
       （查「无间道 2003」仍返回 2002 版）。

    一个必须知道的例外：巨库主站大库的 tmdbId **不区分电影和剧集**，而
    TMDB 的电影 / 剧集 ID 是两套独立编号，会撞号。真机实测电影 155
    《蝙蝠侠：黑暗骑士》按 ID 会命中剧集 155《歪星撞地球》，2275
    《将军的女儿》会命中 1976 年剧集《老版无敌女金刚》。所以 ID 轮保留了
    唯一一道安全网：主站返回的 typeId 与 Kodi 库类型冲突就视为「ID 没找到
    正确影片」，交给阶段 B。80 部真机库里因此有 4 部落到阶段 B，救回 3 部。

图片来源
    poster            <- 主站大库 pic（img.jukuku.xyz / s.tutu.pm 主站图床，稳定可下）
    fanart/thumb/landscape/banner <- 主站大库 backdropPath（TMDB 原图，经巨库代理）
    keyart            <- 可选 --detail 时取主站详情 pic2（另一张竖版海报）
    图片统一经 daemon 的 /api/image/proxy 下载到
    special://userdata/Thumbnails/juku_art/ 落盘，art.url 写成绝对路径；
    Kodi 显示时零外网依赖，彻底不再需要 chkposterurl.py 去擦 wsrv.nl 的屁股。
    这个目录本身就是 Kodi 的纹理缓存区，图会被直接加载（真机截图已确认
    海报/背景正常显示），因此不会再额外产生 Textures.db 缓存副本。

并行 / 静默（--watch，已停用）
    曾试过在 UpdateLibrary 的同时用 --watch 后台并行下图，但实测会和 Kodi 的
    scraper 抢视频库写锁，刮削会卡在某一部影片上很久，体验很差，autotmdb 已改回
    「等刮削全部结束再下图」。--watch 代码保留但不再被调用。
    前台运行时显示进度条「正在下载图片元数据，请稍侯...」，第二行是累计流量
    与张数「已下载 12.56 MB（46 张）｜ 已完成 120/312」，每 0.25 秒随下载进度
    刷新，用户能看出进程在动而不是卡死；结束后弹一个不含插件名的简易结果窗口
    （顺带给出本次下载总量）；--quiet 才完全静默。

大图缩小
    Kodi 浏览海报列表时几 MB 的原图会拖慢翻页。本轮**新下载**的图若 >1MB，
    等比缩到「长边 <=1920、短边 <=1080」；菜单「补齐全库图片」(--full-art)
    除做完后扫整个 Thumbnails/juku_art 目录，对仍 >1MB 的图每轮把长宽
    各乘 0.9 继续缩，直到小于 1MB（短边 360px / 12 轮兜底）。统一写回原路径（art.url 不变），保持宽高比；
    缩小后反而更大的文件保持原样。真机 Pillow 10.2.0 可用（不含 WebP 解码），
    WebP 大图会跳过并留日志，不破坏原图。

存量远程图统一处理
    插件安装前刮削过的影片，art 表里往往留着 wsrv.nl 代理、TMDB / fanart.tv
    原图等国内下图困难的地址。巨库可用时：
      - 日常刮削只处理「本次新增条目 ID」及其演员/导演/合集图，不按目录路径放大、不扫全库；
      - 菜单「调用巨库插件补齐全库图片」(--full-art) 才扫全库。
    所有远程图一律落盘到本地，不再保留 127.0.0.1:17654 代理：落盘后 Kodi
    直接读本地文件，零网络依赖、加载更快，也不会因插件停用而变成死链。
    movie.c08/c20 同步更新。

    actor.art_urls 不再处理（SYNC_ACTOR_ART_URLS=False）：皮肤的 castphoto.py
    已改为优先读 art 表里 actor 的 thumb（本地路径优先），art_urls 只作兜底。
    逐条解析 + 包装 2750 条旧字段纯属浪费，每次刮削可省 1~2 秒。

    重要：落盘文件的**后缀必须按内容真实编码决定**。主站图床/巨库代理常把
    WebP 内容挂在 .jpg 地址上；若照 URL 后缀存成 .jpg，Kodi 纹理解码器会因
    "扩展名与内容不符" 静默失败，皮肤里 $INFO[ListItem.Art(landscape)] 一类
    控件显示空白（真机实测：14 个真 JPEG/.jpg 与 5 个 WebP/.webp 全部成功缓存，
    10 个 WebP/.jpg 全部加载失败）。改成 .webp 后同一文件立即被 Kodi 正常解码。

不做什么
    不建巨库私有库、不生成 plugin:// 播放链接、不改 files / path / uniqueid，
    播放路径完全保持 Kodi 原生本地文件。不把 juku.db 本地缓存当元数据来源。
    主站大库没有的图（演员头像、clearlogo/clearart/discart、合集图）也一律
    经巨库代理落盘；只有代理与原图都取不到时才暂时保留代理 URL。

关于网盘登录
    主站元数据大库与图片代理走的是 daemon 的设备级 app session（自动注册、
    401 自动刷新），既不需要绑定 115/夸克/百度等网盘，也不需要登录巨库账号；
    网盘凭证只用于 user_pan 播放与私有库同步。所以「装了插件但没登录任何网盘」
    时本脚本依然可用。

命令行自测（CoreELEC 上 SSH 执行）
    python3 jukuposter.py --path /storage/videos/.../待看 --dry-run
    python3 jukuposter.py --path /storage/videos/.../待看
    python3 jukuposter.py --all --dry-run              # 全库体检
    python3 jukuposter.py --all --detail               # 额外取主站详情 pic2
    python3 jukuposter.py --all --localize-remote --art-limit 200
    python3 jukuposter.py --repair-only --dry-run      # 体检历史图片后缀
    python3 jukuposter.py --repair-only                # 修正历史图片后缀并更新引用
    python3 jukuposter.py --all --no-normalize         # 不统一处理存量远程图
    python3 jukuposter.py --full-art --dry-run         # 菜单项：全库图片统一（演练）
    python3 jukuposter.py --watch                      # autotmdb 内部使用：后台并行静默下图

巨库插件缺席时的降级
    autotmdb.py 的入库/识别只依赖 Kodi 自带的 TMDB scraper，与巨库无关；
    但后台 --watch 会无条件启动。若巨库插件被禁用或未安装（不是
    "已安装但 daemon 暂时没起来"），先弹出
    「强烈建议安装/启用巨库插件，可以快速生成海报数据！」，再走
    fallback_without_juku()：art 表与 actor.art_urls 里指向
    127.0.0.1:17654 的死代理 URL，优先改指向 Kodi 自己已经缓存好的
    Thumbnails 本地文件（离线也能显示），没有缓存的则连同 wsrv.nl 前缀
    一起还原成原始图片地址；已落盘的本地图片一律保持不动。
    可用 FALLBACK_WITHOUT_JUKU = False 关掉这一层。
"""

import os
import re
import sys
import json
import glob
import shutil
import time
import hashlib
import sqlite3
import traceback
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

SCRIPTS_DIR = "/storage/.kodi/addons/skin.confluence.diy/scripts"
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

try:
    import xbmc
    import xbmcgui
    import xbmcvfs
    IN_KODI = True
except ImportError:
    IN_KODI = False

    class _XbmcStub(object):
        LOGDEBUG, LOGINFO, LOGWARNING, LOGERROR = 0, 1, 2, 3

        @staticmethod
        def log(msg, level=1):
            print("[jukuposter][%d] %s" % (level, msg))

        @staticmethod
        def getInfoLabel(label):
            return ""

        @staticmethod
        def getCondVisibility(cond):
            return False

        @staticmethod
        def sleep(ms):
            time.sleep(ms / 1000.0)

        @staticmethod
        def executebuiltin(cmd):
            print("[jukuposter][BUILTIN] " + cmd)

        class Monitor(object):
            @staticmethod
            def abortRequested():
                return False

            @staticmethod
            def waitForAbort(sec):
                time.sleep(sec)
                return False

    class _VfsStub(object):
        @staticmethod
        def translatePath(p):
            return p

    class _GuiStub(object):
        NOTIFICATION_INFO, NOTIFICATION_ERROR = "info", "error"

        class Window(object):
            def __init__(self, wid):
                pass

            def getProperty(self, key):
                return ""

        class Dialog(object):
            @staticmethod
            def notification(h, t, icon=None, ms=5000):
                print("[jukuposter][NOTICE] %s - %s" % (h, t))

            @staticmethod
            def ok(h, t):
                print("[jukuposter][OK] %s - %s" % (h, t))

        class DialogProgressBG(object):
            @staticmethod
            def create(h, t=""):
                print("[jukuposter][PROGRESS] %s" % h)

            @staticmethod
            def update(pct, h="", t=""):
                print("[jukuposter][PROGRESS] %d%% %s" % (pct, t))

            @staticmethod
            def close():
                pass

    xbmc = _XbmcStub()
    xbmcgui = _GuiStub()
    xbmcvfs = _VfsStub()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------
DAEMON_BASE = "http://127.0.0.1:17654"
KODI_DB_GLOB = "/storage/.kodi/userdata/Database/MyVideos*.db"

# 图片落盘目录：special://userdata/Thumbnails/juku_art/
# Kodi 内用 xbmcvfs 解析；SSH 外部执行（stub）时回落到 CoreELEC 的绝对路径。
ART_DIR_SPECIAL = "special://userdata/Thumbnails/juku_art"
ART_DIR_FALLBACK = "/storage/.kodi/userdata/Thumbnails/juku_art"
ART_DIR_OLD = "/storage/.kodi/userdata/addon_data/skin.confluence.diy/juku_art"
ADDON_DATA_DIR = "/storage/.kodi/userdata/addon_data/skin.confluence.diy"
USERDATA_THUMBS = "/storage/.kodi/userdata/Thumbnails"


def _resolve_art_dir():
    try:
        p = xbmcvfs.translatePath(ART_DIR_SPECIAL)
        if p and p != ART_DIR_SPECIAL and p.startswith("/"):
            return p.rstrip("/")
    except Exception:
        pass
    return ART_DIR_FALLBACK


ART_DIR = _resolve_art_dir()

MAIN_MATCH_BATCH = 50          # 一次 batch-match 提交多少个条目（与插件前端一致）
MAIN_MATCH_TIMEOUT = 60        # 主站转发可能稍慢
IMAGE_TIMEOUT = 8              # 巨库代理命中通常 <0.1s；失败要快速跳过，别等 15s
DIRECT_IMAGE_TIMEOUT = 3       # 代理失败后直连原图的兜底超时（国内多半不通，别拖太久）
TRY_DIRECT_ON_PROXY_FAIL = True
DOWNLOAD_TO_LOCAL = True       # 主站大库图片落盘，art.url 写本地绝对路径
FALLBACK_TO_PROXY = True       # 下载失败时退成巨库本地图片代理 URL
OVERWRITE_ART = True           # 用主站大库图片覆盖 scraper 留下的旧图

# 匹配策略：ID 优先，只有 ID 没找到影片才用标准片名+年份
ID_FIRST_MATCH = True
ID_MATCH_TYPES = ("tmdb_id", "imdb_id", "tmdbId", "imdbId")
RESOLVE_IMDB_TO_TMDB = True    # 只有 IMDB ID 时，借 daemon 的 TMDB 反查换出 TMDB ID

# 存量远程图统一处理（巨库可用时）
# 日常刮削只处理 autotmdb 传来的「本次新增 ID」；菜单「补齐全库图片」才扫全库。
NORMALIZE_REMOTE_ART = True    # wsrv.nl / TMDB / fanart.tv / 旧代理统一改成巨库处理过的
NORMALIZE_WORKERS = 12         # 并发下图线程数
NORMALIZE_PROBE_N = 3          # 每个图床先试 3 张；只有全部失败才判定该域名不可用
PROGRESS_REFRESH_SEC = 0.25    # 进度条刷新节流：每 0.25s 最多刷一次，够快又不拖慢下图

# 大图压缩：Kodi 浏览海报列表时，几 MB 的原图会拖慢翻页。
# 日常下载：新下的图 > 1MB 就按比例缩到「长边 <=1920、短边 <=1080」。
# 全库补图：已有图若尺寸合规但仍 > 1MB，再等比缩 10%（长宽各乘 0.9）。
COMPACT_MIN_BYTES = 1024 * 1024
COMPACT_MAX_LONG = 1920
COMPACT_MAX_SHORT = 1080
COMPACT_EXTRA_SCALE = 0.9
COMPACT_MIN_SHORT = 360       # 短边下限，防止无限循环把图缩成糊图
COMPACT_MAX_LOOPS = 12        # 兜底最多连缩 12 轮
SYNC_ACTOR_ART_URLS = False    # 不动 actor.art_urls：castphoto.py 已改以 art 表为准，
                               # 逐条解析+包装 2750 条 art_urls 纯属浪费（每次省 1~2s）
MIGRATE_ART_DIR = True         # 把旧目录已落盘的图迁到 Thumbnails/juku_art 并更新引用

# 并行模式：autotmdb 一触发 UpdateLibrary 就 RunScript(--watch) 启动本脚本，
# 后台静默轮训 Kodi 库，攒够几部就立刻走主站大库下图，与 scraper 同步进行。
WATCH_POLL_SEC = 3             # 轮询间隔
WATCH_SETTLE_SEC = 5           # 新条目出现后等几秒再处理，避免抓到 scraper 写了一半的记录
WATCH_BATCH_MIN = 4            # 攒够几部就提交一批
WATCH_FLUSH_SEC = 12           # 不足一批时最长等多久也提交
WATCH_MAX_BATCH = 40           # 单批上限
WATCH_FINAL_WAIT_SEC = 10      # 收到扫描完成信号后再等几秒收尾
WATCH_IDLE_SEC = 90            # 进度窗口关闭且无新增多久后自行退出
WATCH_MAX_SEC = 900            # 兜底总超时

LOCALIZE_ALL_ART = False       # 需要把残留远程图也全部落盘时加 --localize-remote
FILL_TEXT_FROM_MAINSITE = True # 用主站中文元数据补全 Kodi 里为空的文字字段（只补空）
FIX_NFO_ART_FIELDS = True      # 同步修 movie.c08/c20 里的海报/fanart URL
REPAIR_ART_EXTENSIONS = True   # 修正历史落盘图片「后缀与真实编码不符」（Kodi 会显示空白）
FALLBACK_WITHOUT_JUKU = True   # 巨库插件被禁用/未安装时，还原死代理 URL 交给 Kodi 自己下图
FALLBACK_USE_TEXTURE_CACHE = True  # 优先复用 Kodi 已缓存的图，已有海报不因巨库缺席而消失
NO_JUKU_HINT = "强烈建议安装/启用巨库插件，可以快速生成海报数据！"
JUKU_ADDON_DIR = "/storage/.kodi/addons/plugin.video.juku"
FETCH_MAIN_SITE_DETAIL = False # --detail：取主站详情 pic2 作为 keyart（每部约 1.8s）
MAX_ITEMS = 0                  # 0 = 不限
MAX_ART_LOCALIZE = 0           # 0 = 不限
COMMIT_EVERY = 10              # 每处理 N 个条目提交一次，避免中断丢结果
ART_COMMIT_EVERY = 40

TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/original"
RE_TECH = re.compile(
    r"(?i)\b(2160p|1080[ip]|720p|480p|4k|8k|hdr10?\+?|dolby|vision|"
    r"bluray|blu-ray|remux|web-?dl|webrip|hdtv|bdrip|dvdrip|x26[45]|"
    r"h26[45]|hevc|avc|10bit|dts|atmos|truehd|ddp?5|aac|flac|iso)\b")
RE_YEAR = re.compile(r"((?:19|20)\d{2})")

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


_QUIET = False                 # 后台静默模式：不弹通知、不建进度条、不弹结果窗口

# 前台运行时给用户看的文字（不出现插件名，只描述在做的事）
PROGRESS_TITLE = "正在下载图片元数据，请稍侯..."
RESULT_TITLE = "图片下载完成"


def set_quiet(v):
    global _QUIET
    _QUIET = bool(v)


class _NullProgress(object):
    """后台静默时替代 DialogProgressBG，接口一致但什么都不显示。"""
    def create(self, *a, **kw):
        return self
    def update(self, *a, **kw):
        pass
    def close(self):
        pass


def make_progress():
    if _QUIET:
        return _NullProgress()
    try:
        return xbmcgui.DialogProgressBG()
    except Exception:
        return _NullProgress()


def log(msg, level=xbmc.LOGINFO):
    try:
        xbmc.log("[JukuPoster] " + str(msg), level)
    except Exception:
        pass


def notify(heading, text, is_error=False, ms=5000, force=False):
    """静默模式下只写日志；force=True 用于必须让用户看到的降级提示。"""
    if not (_QUIET and not force):
        try:
            icon = xbmcgui.NOTIFICATION_ERROR if is_error else xbmcgui.NOTIFICATION_INFO
            xbmcgui.Dialog().notification(heading, text, icon, ms)
        except Exception:
            pass
    log("%s - %s" % (heading, text), xbmc.LOGERROR if is_error else xbmc.LOGINFO)


def http_json(method, path, body=None, timeout=20):
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(DAEMON_BASE + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"success": False, "error": str(e)}


def http_bytes(url, timeout=IMAGE_TIMEOUT):
    try:
        with _OPENER.open(urllib.request.Request(url), timeout=timeout) as resp:
            return resp.read()
    except Exception:
        return b""


def proxy_url(url):
    if url.startswith(DAEMON_BASE + "/api/image/proxy"):
        return url
    return DAEMON_BASE + "/api/image/proxy?url=" + urllib.parse.quote(url, safe="")


def unwrap_proxy(url):
    """拆掉 wsrv.nl / 巨库本地代理前缀，取出里面的原始图片地址。"""
    for mark in ("/api/image/proxy?url=", "wsrv.nl/?url="):
        if mark in url:
            inner = url.split(mark, 1)[1].split("&", 1)[0]
            return urllib.parse.unquote(inner)
    return url


def to_int(v):
    try:
        return int(str(v).strip())
    except (TypeError, ValueError):
        return 0


def first_year(*vals):
    for v in vals:
        m = RE_YEAR.search(str(v or ""))
        if m:
            return m.group(1)
    return ""


# ---------------------------------------------------------------------------
# 数据库 / 守护进程
# ---------------------------------------------------------------------------
def get_video_db():
    try:
        from kodidb import get_video_db_path
        p = get_video_db_path()
        if p and os.path.exists(p):
            return p
    except Exception as e:
        log("kodidb 不可用，改用版本号兜底: %s" % e, xbmc.LOGWARNING)
    found = []
    for p in glob.glob(KODI_DB_GLOB):
        m = re.search(r"MyVideos(\d+)\.db$", p)
        if m:
            found.append((int(m.group(1)), p))
    return max(found)[1] if found else None


def daemon_ready():
    r = http_json("GET", "/api/private/libraries", timeout=5)
    return bool(r.get("success"))


def juku_addon_available():
    """区分「插件被禁用/未安装」与「已安装但 daemon 暂时没启动」。

    前者必须降级，否则 art 表里所有 127.0.0.1:17654 代理 URL 都指向死端口；
    后者只是用户还没打开一次插件，不该动库。
    """
    if not os.path.exists(os.path.join(JUKU_ADDON_DIR, "addon.xml")):
        return False
    for p in glob.glob("/storage/.kodi/userdata/Database/Addons*.db"):
        try:
            c = sqlite3.connect("file:" + p + "?mode=ro", uri=True, timeout=3)
            row = c.execute(
                "SELECT enabled FROM installed WHERE addonID='plugin.video.juku'"
            ).fetchone()
            c.close()
            if row is not None:
                return str(row[0]) in ("1", "True", "true")
        except Exception:
            pass
    return True   # 查不到就当可用，避免误降级


def unwrap_all_proxies(url):
    """反复拆掉巨库本地代理 / wsrv.nl 前缀，拿到最里层的原始图片地址。"""
    prev = None
    while url != prev:
        prev = url
        url = unwrap_proxy(url)
    return url


def _parse_new_ids(new_ids):
    """把 autotmdb 写进窗口属性的新增 ID 整理成整数集合。"""
    out = {}
    for key in ("movie", "tvshow", "episode"):
        vals = set()
        if isinstance(new_ids, dict):
            for v in (new_ids.get(key) or []):
                try:
                    n = int(v)
                except (TypeError, ValueError):
                    continue
                if n > 0:
                    vals.add(n)
        out[key] = vals
    return out


def _movie_rows_by_ids(conn, movie_ids):
    marks = ",".join("?" * len(movie_ids))
    return conn.execute(
        "SELECT m.idMovie, m.c00, m.c07, m.premiered, f.strFilename, m.c16, "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=m.idMovie "
        "  AND u.media_type='movie' AND u.type='tmdb' LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=m.idMovie "
        "  AND u.media_type='movie' AND u.type='imdb' LIMIT 1) "
        "FROM movie m JOIN files f ON f.idFile=m.idFile "
        "WHERE m.idMovie IN (%s) ORDER BY m.idMovie" % marks,
        list(movie_ids)).fetchall()


def _show_rows_by_ids(conn, show_ids):
    marks = ",".join("?" * len(show_ids))
    return conn.execute(
        "SELECT s.idShow, s.c00, s.c05, s.c06, s.c07, s.c08, s.c09, s.c10, s.c11, "
        " (SELECT f2.strFileName FROM episode e2 JOIN files f2 ON f2.idFile=e2.idFile "
        "  WHERE e2.idShow=s.idShow ORDER BY e2.idEpisode LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=s.idShow "
        "  AND u.media_type='tvshow' AND u.type='tmdb' LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=s.idShow "
        "  AND u.media_type='tvshow' AND u.type='imdb' LIMIT 1) "
        "FROM tvshow s WHERE s.idShow IN (%s) ORDER BY s.idShow" % marks,
        list(show_ids)).fetchall()


def collect_items(conn, target_path, new_ids=None):
    """从 Kodi 库取出 autotmdb 刮削得到的标准片名 / 年份 / TMDB & IMDB ID。

    new_ids 不为 None 时按「本次新增条目 ID」精确取数，完全忽略 target_path：
    单文件刮削时 autotmdb 传过来的目录往往是父目录，按路径 LIKE 会把同一
    父目录下已入库的其它电影也拉进来（表现为刮一部、全库下图）。
    new_ids=None 才退回旧的按路径过滤（命令行手动调用 / 旧版 autotmdb）。
    """
    if new_ids is not None:
        ids = _parse_new_ids(new_ids)
        movie_ids = ids["movie"]
        show_ids = set(ids["tvshow"])
        ep_ids = ids["episode"]
        # 已有剧集新增单集时 tvshow 表不会新增记录，要从 episode 反查 idShow。
        if ep_ids:
            marks = ",".join("?" * len(ep_ids))
            for (sid,) in conn.execute(
                    "SELECT DISTINCT idShow FROM episode WHERE idEpisode IN (%s)" % marks,
                    list(ep_ids)):
                if sid:
                    show_ids.add(sid)
        out = []
        if movie_ids:
            for r in _movie_rows_by_ids(conn, movie_ids):
                mid, title, year, premiered, file_name, orig, tmdb, imdb = r
                out.append(_make_item(
                    "movie", mid, title or "",
                    first_year(year, premiered, file_name),
                    file_name or "", orig or "", to_int(tmdb), imdb or ""))
        if show_ids:
            for r in _show_rows_by_ids(conn, show_ids):
                sid, title = r[0], r[1]
                year = first_year(*(list(r[2:9]) + [r[9]]))
                out.append(_make_item("tvshow", sid, title or "", year,
                                      r[9] or "", "", to_int(r[10]), r[11] or ""))
        return out

    bare = (target_path or "").rstrip("/")
    like = bare + "/%" if bare else "%"
    with_sep = bare + "/" if bare else ""
    where = "WHERE p.strPath LIKE ? OR p.strPath IN (?, ?)" if bare else "WHERE 1=1"
    args = (like, with_sep, bare) if bare else ()

    movies = conn.execute(
        "SELECT m.idMovie, m.c00, m.c07, m.premiered, f.strFilename, m.c16, "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=m.idMovie "
        "  AND u.media_type='movie' AND u.type='tmdb' LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=m.idMovie "
        "  AND u.media_type='movie' AND u.type='imdb' LIMIT 1) "
        "FROM movie m JOIN files f ON f.idFile=m.idFile "
        "JOIN path p ON p.idPath=f.idPath " + where + " ORDER BY m.idMovie",
        args).fetchall()

    shows = conn.execute(
        "SELECT DISTINCT s.idShow, s.c00, s.c05, s.c06, s.c07, s.c08, s.c09, s.c10, s.c11, "
        " (SELECT f2.strFileName FROM episode e2 JOIN files f2 ON f2.idFile=e2.idFile "
        "  WHERE e2.idShow=s.idShow ORDER BY e2.idEpisode LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=s.idShow "
        "  AND u.media_type='tvshow' AND u.type='tmdb' LIMIT 1), "
        " (SELECT u.value FROM uniqueid u WHERE u.media_id=s.idShow "
        "  AND u.media_type='tvshow' AND u.type='imdb' LIMIT 1) "
        "FROM tvshow s JOIN episode e ON e.idShow=s.idShow "
        "JOIN files f ON f.idFile=e.idFile "
        "JOIN path p ON p.idPath=f.idPath " + where + " ORDER BY s.idShow",
        args).fetchall()

    out = []
    for r in movies:
        mid, title, year, premiered, file_name, orig, tmdb, imdb = r
        out.append(_make_item("movie", mid, title or "",
                              first_year(year, premiered, file_name),
                              file_name or "", orig or "", to_int(tmdb), imdb or ""))
    for r in shows:
        sid, title = r[0], r[1]
        year = first_year(*(list(r[2:9]) + [r[9]]))
        out.append(_make_item("tvshow", sid, title or "", year,
                              r[9] or "", "", to_int(r[10]), r[11] or ""))
    return out


def _make_item(kind, row_id, title, year, file_name, orig, tmdb, imdb):
    return {
        "kind": kind,
        "id": row_id,
        "key": "%s:%s" % (kind, row_id),
        "title": title,                       # Kodi 里的标准片名，用作匹配主输入
        "year": year,
        "file_name": file_name,
        "original_title": orig,
        "tmdb_id": tmdb,
        "imdb_id": imdb,
        "alt_title": guess_alt_title(file_name),
        "query_title": title,
    }


def guess_alt_title(file_name):
    """从文件名开头提取英文原名，作为主站匹配的别名线索（中文大库里也存了原名）。"""
    base = os.path.splitext(os.path.basename(str(file_name or "")))[0]
    words = []
    for p in re.split(r"[\._\-\s]+", base):
        if not p or not re.fullmatch(r"[A-Za-z0-9'&]+", p):
            if words:
                break
            continue
        if RE_TECH.fullmatch(p) or re.fullmatch(r"(?:19|20)\d{2}", p):
            break
        words.append(p)
        if len(words) >= 8:
            break
    return " ".join(words)


# ---------------------------------------------------------------------------
# 巨库插件内部逻辑：批量匹配主站元数据大库
# ---------------------------------------------------------------------------
def match_payload_item(it, use_ids=True):
    tid = it["tmdb_id"] if use_ids else 0
    return {
        "key": it["key"],
        "title": it["query_title"],
        "alt_title": it["alt_title"],
        "year": it["year"],
        "imdb_id": it["imdb_id"] if use_ids else "",
        "tmdb_id": tid,
        "tmdbId": tid,
        "sha": "",
        "file_name": it["file_name"],
        "file_size": 0,
    }


def batch_match(items, use_ids=True):
    """POST /api/mv/videos/batch-match —— Go daemon 的 BatchMatchPipeline 转发主站大库。

    返回 {key: result}；result 形如
        {"key":..., "matched":true, "matchType":"tmdb_id"|"title",
         "video":{"id","title","originalName","pic","backdropPath","typeId",
                  "year","area","director","starring","content","tags","tmdbId",...}}
    """
    out = {}
    for i in range(0, len(items), MAIN_MATCH_BATCH):
        chunk = items[i:i + MAIN_MATCH_BATCH]
        r = http_json("POST", "/api/mv/videos/batch-match",
                      {"items": [match_payload_item(x, use_ids=use_ids) for x in chunk]},
                      timeout=MAIN_MATCH_TIMEOUT)
        if not r.get("success"):
            log("主站批量匹配失败（第 %d 批）: %s" %
                (i // MAIN_MATCH_BATCH + 1, r.get("error") or r.get("message")),
                xbmc.LOGWARNING)
            continue
        results = ((r.get("data") or {}).get("results") or [])
        for res in results:
            if isinstance(res, dict) and res.get("key") is not None:
                out[str(res["key"])] = res
        log("主站批量匹配 第 %d 批：提交 %d，返回 %d" %
            (i // MAIN_MATCH_BATCH + 1, len(chunk), len(results)))
    return out


def resolve_imdb_to_tmdb(imdb_id, kind="movie"):
    """只有 IMDB ID 时，借 daemon 的 TMDB 代理反查 TMDB ID。

    实测 /api/tmdb/search?query=tt0133093 -> id=603 (movie)，
    tt0903747 -> id=1396 (tv)，主站 batch-match 只认 tmdb_id 做精准命中。
    """
    if not imdb_id or not RESOLVE_IMDB_TO_TMDB:
        return 0
    path = "/api/tmdb/search?query=" + urllib.parse.quote(str(imdb_id), safe="")
    d = http_json("GET", path, timeout=20)
    if not d.get("success") and not d.get("data"):
        return 0
    items = (d.get("data") or {}).get("results") or []
    want = "tv" if kind == "tvshow" else "movie"
    for x in items:
        if not isinstance(x, dict):
            continue
        mt = str(x.get("media_type") or "")
        if mt and mt != want:
            continue
        tid = to_int(x.get("id"))
        if tid:
            return tid
    return 0


def norm_key(s):
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", str(s or "").lower())


def title_compatible(kodi_title, v):
    """片名一致（或命中主站记录的别名）——只在「按片名查找」这一轮使用。

    ID 精准命中时不做这个校验：真机实测「片名故意写错 + tmdb_id=603」
    主站依然返回正确的《黑客帝国》，此时片名不符说明是 Kodi scraper 把
    片名认错了，主站按 ID 给出的才是正解。只有按标题匹配时，才需要靠
    片名 / 年份 / 类型三重校验防错配。
    """
    k = norm_key(kodi_title)
    if not k:
        return False
    for name in (v.get("title"), v.get("originalName"), v.get("original_name")):
        nk = norm_key(name)
        if not nk:
            continue
        if nk == k:
            return True
        # 互为子串时限制长度差，避免「无间道」被「无间道三部曲」吃掉
        if (k in nk or nk in k) and abs(len(nk) - len(k)) <= 3:
            return True
    return False


def _usable_video(res):
    if not res or not res.get("matched"):
        return None, "主站大库未匹配"
    v = res.get("video") or {}
    if not v or not v.get("title"):
        return None, "主站返回无 video"
    return v, ""


def id_match_ok(it, res):
    """阶段 A：TMDB/IMDB ID 精准命中即采用，ID 本身就唯一确定影片。

    真机实测：带 tmdb_id=603、片名写成「错误的片名XYZ」，主站仍返回
    matchType=tmdb_id / 《黑客帝国》/ tmdbId=603；带一个不存在的 ID 则
    直接 matched=false（不会偷偷回退成标题匹配）。因此这一轮只校验
    「确实是靠 ID 命中」+「返回的 ID 与提交的一致」，不比较片名/年份。
    """
    v, why = _usable_video(res)
    if v is None:
        return False, why
    mt = str(res.get("matchType") or "")
    if mt not in ID_MATCH_TYPES:
        return False, "非 ID 精准命中（matchType=%s）" % (mt or "无")
    rid = to_int(v.get("tmdbId") or v.get("tmdb_id"))
    if it["tmdb_id"] and rid and rid != it["tmdb_id"]:
        return False, "TMDB ID 冲突（提交 %s / 返回 %s）" % (it["tmdb_id"], rid)
    # 唯一保留的安全网：主站偶尔把电影 ID 挂到剧集记录上（真机见过
    # 「西点揭秘 1999」按 ID 返回 1976 年的剧集）。这不是片名/年份校验，
    # 只排除明显脏数据，被挡下的条目会进入阶段 B 用片名+年份重查。
    type_id = to_int(v.get("typeId") or v.get("type_id"))
    if type_id:
        if it["kind"] == "movie" and type_id != 1:
            return False, "ID 命中但类型冲突（Kodi 电影 / 主站 typeId=%d）" % type_id
        if it["kind"] == "tvshow" and type_id == 1:
            return False, "ID 命中但类型冲突（Kodi 剧集 / 主站电影 typeId=1）"
    if not ID_FIRST_MATCH:      # 想退回旧版「ID 命中也校验片名年份」时置 False
        return common_checks(it, v)
    return True, ""


def common_checks(it, v):
    """片名一致 / 年份差 <=1 / 类型一致：只在按片名查找这一轮把住。"""
    if not title_compatible(it["title"], v):
        return False, "片名不符（Kodi %s / 主站 %s）" % (it["title"], v.get("title"))
    type_id = to_int(v.get("typeId") or v.get("type_id"))
    if type_id:
        if it["kind"] == "movie" and type_id != 1:
            return False, "类型冲突（Kodi 电影 / 主站剧集 typeId=%d）" % type_id
        if it["kind"] == "tvshow" and type_id == 1:
            return False, "类型冲突（Kodi 剧集 / 主站电影 typeId=1）"
    y1, y2 = to_int(it["year"]), to_int(v.get("year"))
    if y1 > 1900 and y2 > 1900 and abs(y1 - y2) > 1:
        return False, "年份冲突（Kodi %s / 主站 %s）" % (y1, y2)
    return True, ""


def title_match_ok(it, res):
    """阶段 B：只有 ID 都没找到影片时才按「标准片名 + 年份」查找。

    主站按标题匹配时自己不校验年份（查「无间道 2003」仍返回 2002 版），
    所以片名一致 / 年份差 <=1 / 类型一致这三项必须在本地把住。
    """
    v, why = _usable_video(res)
    if v is None:
        return False, why
    return common_checks(it, v)


def site_meta(it, res, with_detail=False):
    """把主站大库返回的 video 整理成本脚本用的元数据（图片地址全部来自主站记录）。"""
    v = res.get("video") or {}
    pic = str(v.get("pic") or "").strip()
    bd = str(v.get("backdropPath") or v.get("backdrop_path") or "").strip()
    backdrop = ""
    if bd.startswith("http"):
        backdrop = bd
    elif bd.startswith("/"):
        backdrop = TMDB_IMAGE_BASE + bd

    keyart = ""
    if with_detail and v.get("id"):
        d = http_json("GET", "/api/mv/videos/%s" % v["id"], timeout=25)
        dd = (d.get("data") or {}) if isinstance(d, dict) else {}
        pic2 = str(dd.get("pic2") or "").strip()
        if pic2 and pic2 != pic:
            keyart = pic2
        if not backdrop and pic2:
            backdrop = pic2

    tags = v.get("tags") or []
    genre = "/".join(str(x) for x in tags if x) if isinstance(tags, list) else str(tags)
    return {
        "title": str(v.get("title") or it["title"]).strip(),
        "original_name": str(v.get("originalName") or "").strip(),
        "year": str(v.get("year") or "").strip(),
        "poster_url": pic,                # 主站图床竖版海报
        "backdrop_url": backdrop,         # 主站记录的 TMDB 横版背景图
        "keyart_url": keyart,             # 主站详情 pic2（可选）
        "summary": str(v.get("content") or "").strip(),
        "directors": str(v.get("director") or "").strip(),
        "starring": str(v.get("starring") or "").strip(),
        "genres": genre,
        "area": str(v.get("area") or "").strip(),
        "tmdb_id": to_int(v.get("tmdbId") or v.get("tmdb_id")),
        "video_id": str(v.get("id") or ""),
        "match_type": str(res.get("matchType") or ""),
        "source": "main-site",
    }


# ---------------------------------------------------------------------------
# 图片：主站大库地址 -> 巨库加速代理 -> 本地磁盘
# ---------------------------------------------------------------------------
def image_ext(url):
    m = re.search(r"\.(jpg|jpeg|png|webp|gif|avif)(?:\?|$)", url, re.IGNORECASE)
    return "." + m.group(1).lower() if m else ".jpg"


def sniff_ext(data, url=""):
    """按文件真实编码定后缀，绝不照 URL 后缀猜。

    巨库代理/主站图床会把 WebP 内容挂在 .jpg 地址上，存成 .jpg 后 Kodi 解码失败。
    """
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:4] == b"GIF8":
        return ".gif"
    if b"ftypavif" in data[:32]:
        return ".avif"
    return image_ext(url) or ".jpg"


def ensure_correct_ext(path, write=True):
    """本地图片后缀与内容不符时，复制一份正确后缀的文件并返回新路径。

    不删除原文件（可能还有别的引用），由 repair_local_art 统一更新数据库引用。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(32)
        cur = os.path.splitext(path)[1].lower()
        right = sniff_ext(head, path)
        if right == cur or (right == ".jpg" and cur == ".jpeg"):
            return path
        new = os.path.splitext(path)[0] + right
        if write:
            if not os.path.exists(new) or os.path.getsize(new) < 1024:
                shutil.copyfile(path, new)
        return new
    except Exception as e:
        log("检查图片编码失败 %s: %s" % (path, e), xbmc.LOGWARNING)
        return path


def fmt_size(n):
    """把字节数变成「12.56 MB」这样的短文本，给进度条用。"""
    try:
        n = float(n or 0)
    except Exception:
        return "0 B"
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024.0 ** 3)
    if n >= 1024 ** 2:
        return "%.2f MB" % (n / 1024.0 ** 2)
    if n >= 1024:
        return "%.0f KB" % (n / 1024.0)
    return "%d B" % int(n)


def _pil_image():
    """CoreELEC 自带 Pillow（真机 10.2.0）；缺失时优雅跳过压缩。"""
    try:
        from PIL import Image
        return Image
    except Exception as e:
        log("Pillow 不可用，跳过大图缩小: %s" % e, xbmc.LOGWARNING)
        return None


def compact_image(path, extra_if_fit=False):
    """把 >1MB 的图等比缩到「长边 <=1920、短边 <=1080」，写回原路径。

    若缩完仍 >1MB，就每轮把长宽各乘 0.9 继续缩，循环到小于 1MB 为止
    （短边 360px / 12 轮为兜底，避免无限缩成糊图）。始终保持宽高比。
    extra_if_fit=True（全库补图）：尺寸本来就合规但仍 >1MB 的也从 0.9 开始缩。
    返回 (是否改变, 原字节, 新字节, 说明)。
    """
    try:
        old = os.path.getsize(path)
    except OSError:
        return False, 0, 0, "文件不存在"
    if old <= COMPACT_MIN_BYTES:
        return False, old, old, "未超阈值"

    ext = os.path.splitext(path)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png"):
        # 真机 Pillow 没编进 WebP 解码器；目录里的 WebP Current 都 <1MB，
        # 将来若遇到大 WebP 就跳过并留日志，不破坏原图。
        return False, old, old, "暂不支持 %s" % ext
    Image = _pil_image()
    if Image is None:
        return False, old, old, "无图片库"

    tmp = path + ".compact.tmp"
    try:
        with Image.open(path) as im:
            w, h = im.size
            w0, h0 = w, h
            long_side, short_side = max(w, h), min(w, h)
            scale = min(1.0,
                        float(COMPACT_MAX_LONG) / max(1, long_side),
                        float(COMPACT_MAX_SHORT) / max(1, short_side))
            if scale >= 1.0:
                if not extra_if_fit:
                    return False, old, old, "尺寸已合规"
                scale = COMPACT_EXTRA_SCALE

            src = im
            loops = 0
            nw = nh = 0
            while True:
                nw = max(1, int(round(w * scale)))
                nh = max(1, int(round(h * scale)))
                if (nw, nh) == (w, h):
                    break
                out = src.resize((nw, nh), Image.BICUBIC)
                if ext == ".png":
                    out.save(tmp, "PNG", optimize=True)
                else:
                    save_im = out if out.mode in ("RGB", "L") else out.convert("RGB")
                    save_im.save(tmp, "JPEG", quality=82)
                new = os.path.getsize(tmp)
                if new <= COMPACT_MIN_BYTES:
                    break                      # 达标，循环结束
                loops += 1
                if (min(nw, nh) <= COMPACT_MIN_SHORT or
                        loops >= COMPACT_MAX_LOOPS):
                    break                      # 兜底：别缩成糊图
                src, w, h, scale = out, nw, nh, COMPACT_EXTRA_SCALE

        if not nw:
            return False, old, old, "尺寸未变"
        if new >= old:
            os.remove(tmp)
            return False, old, new, "缩小后未变小"
        os.replace(tmp, path)          # 原子替换：路径不变，art 表引用无需改
        note = "%dx%d→%dx%d" % (w0, h0, nw, nh)
        if loops:
            note += " 循环%d轮" % loops
        return True, old, new, note
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        log("图片缩小失败 %s: %s" % (path, e), xbmc.LOGWARNING)
        return False, old, old, str(e)[:60]


def compact_images(paths, full=False, on_progress=None):
    """批量缩小大图。full=False 只处理本次下载的图；True 扫全目录再缩 10%。

    返回 (缩小张数, 省下的字节数)。
    """
    seen, todo = set(), []
    for p in paths or []:
        if not isinstance(p, str) or not p.startswith(ART_DIR) or p in seen:
            continue
        seen.add(p)
        if os.path.isfile(p):
            todo.append(p)
    total = len(todo)
    changed = freed = unsupported = 0
    for i, p in enumerate(todo):
        ok, old, new, note = compact_image(p, extra_if_fit=full)
        if ok:
            changed += 1
            freed += old - new
            log("图片缩小: %s %s  %s → %s" %
                (os.path.basename(p)[:16], note, fmt_size(old), fmt_size(new)))
        elif note.startswith("暂不支持") or note == "无图片库":
            unsupported += 1
        if on_progress:
            try:
                on_progress(i + 1, total, changed)
            except Exception:
                pass
    log("图片缩小：检查 %d 张，实际缩小 %d 张，省下 %s；跳过 %d 张（超限或不支持）" %
        (total, changed, fmt_size(freed), unsupported))
    return changed, freed


def materialize(url, stat=None):
    """返回可写进 Kodi art 表的地址：优先本地文件，失败退巨库本地代理。

    stat 传入 dict 时，把本次「真正从网络下载」的字节累加到 stat["bytes"]，
    缓存命中 / 本地已有的图不计入——进度条上的「已下载 x MB」才是实话。
    """
    if not url:
        return ""
    if url.startswith("/"):
        return ensure_correct_ext(url)
    if not DOWNLOAD_TO_LOCAL:
        return proxy_url(url) if FALLBACK_TO_PROXY else url
    try:
        os.makedirs(ART_DIR, exist_ok=True)
    except Exception as e:
        log("创建图片缓存目录失败: %s" % e, xbmc.LOGWARNING)
        return proxy_url(url) if FALLBACK_TO_PROXY else url

    stem = os.path.join(ART_DIR,
                        hashlib.md5(url.encode("utf-8")).hexdigest())
    try:
        for old in glob.glob(stem + ".*"):
            if os.path.getsize(old) > 1024:
                return ensure_correct_ext(old)
    except Exception:
        pass

    data = http_bytes(proxy_url(url))      # 巨库加速代理（daemon 自带缓存，命中约 0.003s）
    if len(data) < 1024 and TRY_DIRECT_ON_PROXY_FAIL:
        data = http_bytes(url, timeout=DIRECT_IMAGE_TIMEOUT)   # 再试原图直连，短超时
    if len(data) >= 1024:
        dest = stem + sniff_ext(data, url)
        try:
            with open(dest, "wb") as f:
                f.write(data)
            if stat is not None:
                stat["bytes"] = int(stat.get("bytes", 0)) + len(data)
                paths = stat.setdefault("paths", [])
                paths.append(dest)      # 交给后续大图缩小阶段（只缩本次真下的图）
            return dest
        except Exception as e:
            log("保存图片失败: %s" % e, xbmc.LOGWARNING)
    return proxy_url(url) if FALLBACK_TO_PROXY else url


def main_site_arts(meta, dry_run=False, stat=None):
    """按主站大库的图片地址生成 Kodi art 表各类型图片。"""
    poster = meta.get("poster_url") or ""
    wide = meta.get("backdrop_url") or poster
    wanted = {"poster": poster}
    for t in ("fanart", "thumb", "landscape", "banner"):
        if wide:
            wanted[t] = wide
    if meta.get("keyart_url"):
        wanted["keyart"] = meta["keyart_url"]
    out = {}
    for t, u in wanted.items():
        if u:
            out[t] = u if dry_run else materialize(u, stat)
    return out


# ---------------------------------------------------------------------------
# 写 Kodi 库（只动 art 表与文字字段，不碰 files / path / uniqueid）
# ---------------------------------------------------------------------------
def upsert_art(cur, media_id, media_type, art_type, url):
    row = cur.execute(
        "SELECT art_id FROM art WHERE media_id=? AND media_type=? AND type=?",
        (media_id, media_type, art_type)).fetchone()
    if row:
        cur.execute("UPDATE art SET url=? WHERE art_id=?", (url, row[0]))
    else:
        cur.execute("INSERT INTO art(media_id,media_type,type,url) VALUES(?,?,?,?)",
                    (media_id, media_type, art_type, url))


def fix_nfo_art(cur, row_id, arts):
    """movie.c08/c20 也存着海报/fanart URL，不修的话 Kodi 刷新可能写回旧图。"""
    if not FIX_NFO_ART_FIELDS:
        return
    poster = arts.get("poster") or ""
    fanart = arts.get("fanart") or arts.get("thumb") or ""
    if poster:
        cur.execute("UPDATE movie SET c08=? WHERE idMovie=?",
                    ('<thumb aspect="poster">%s</thumb>' % poster, row_id))
    if fanart:
        cur.execute("UPDATE movie SET c20=? WHERE idMovie=?",
                    ('<fanart><thumb>%s</thumb></fanart>' % fanart, row_id))


MOVIE_TEXT_FIELDS = (
    ("c01", "summary"), ("c02", "summary_short"), ("c14", "genres"),
    ("c15", "directors"), ("c16", "original_name"), ("c21", "area"),
)
SHOW_TEXT_FIELDS = (("c01", "summary"), ("c02", "summary_short"),
                    ("c14", "genres"), ("c15", "directors"))


def fill_text(cur, kind, row_id, meta):
    """只补空：autotmdb/TMDB scraper 已写好的标准片名与年份一律不动。"""
    if not FILL_TEXT_FROM_MAINSITE:
        return 0
    table, id_col = ("movie", "idMovie") if kind == "movie" else ("tvshow", "idShow")
    fields = MOVIE_TEXT_FIELDS if kind == "movie" else SHOW_TEXT_FIELDS
    row = cur.execute("SELECT %s FROM %s WHERE %s=?" %
                      (",".join(c for c, _ in fields), table, id_col),
                      (row_id,)).fetchone()
    if not row:
        return 0
    vals = dict(meta)
    vals["summary_short"] = (meta.get("summary") or "")[:300]
    changed = 0
    for i, (col, key) in enumerate(fields):
        val = vals.get(key)
        if val in (None, "") or row[i] not in (None, "", "None"):
            continue
        cur.execute("UPDATE %s SET %s=? WHERE %s=?" % (table, col, id_col),
                    (str(val), row_id))
        changed += 1
    return changed


def migrate_art_dir(cur, dry_run=False):
    """旧目录 juku_art -> special://userdata/Thumbnails/juku_art，并更新所有引用。

    幂等：目标文件已存在且非空就跳过移动；数据库引用按前缀批量替换，
    即使文件早已被手工搬走也能把 art 表 / movie.c08,c20 指到新目录。
    """
    if not MIGRATE_ART_DIR or ART_DIR_OLD == ART_DIR:
        return 0
    moved = 0
    if os.path.isdir(ART_DIR_OLD):
        if not dry_run:
            try:
                os.makedirs(ART_DIR, exist_ok=True)
            except Exception as e:
                log("创建图片目录失败 %s: %s" % (ART_DIR, e), xbmc.LOGWARNING)
        try:
            for name in os.listdir(ART_DIR_OLD):
                src = os.path.join(ART_DIR_OLD, name)
                if not os.path.isfile(src):
                    continue
                dst = os.path.join(ART_DIR, name)
                if os.path.exists(dst) and os.path.getsize(dst) > 1024:
                    continue
                moved += 1
                if not dry_run:
                    try:
                        shutil.move(src, dst)
                    except Exception as e:
                        log("迁移图片失败 %s: %s" % (src, e), xbmc.LOGWARNING)
        except Exception as e:
            log("扫描旧图片目录失败: %s" % e, xbmc.LOGWARNING)

    fixed = 0
    rows = cur.execute(
        "SELECT art_id,url FROM art WHERE url LIKE ?", (ART_DIR_OLD + "%",)).fetchall()
    for art_id, url in rows:
        new = ART_DIR + url[len(ART_DIR_OLD):]
        fixed += 1
        if dry_run:
            continue
        # 引用还在旧目录但文件没搬到新目录时补一次
        if not os.path.exists(new) and os.path.isfile(url):
            try:
                os.makedirs(os.path.dirname(new), exist_ok=True)
                shutil.move(url, new)
            except Exception:
                continue
        cur.execute("UPDATE art SET url=? WHERE art_id=?", (new, art_id))
    for mid, c08, c20 in cur.execute(
            "SELECT idMovie,c08,c20 FROM movie WHERE c08 LIKE ? OR c20 LIKE ?",
            ("%" + ART_DIR_OLD + "%", "%" + ART_DIR_OLD + "%")).fetchall():
        n08 = (c08 or "").replace(ART_DIR_OLD, ART_DIR)
        n20 = (c20 or "").replace(ART_DIR_OLD, ART_DIR)
        if not dry_run and n08 != c08:
            cur.execute("UPDATE movie SET c08=? WHERE idMovie=?", (n08, mid))
        if not dry_run and n20 != c20:
            cur.execute("UPDATE movie SET c20=? WHERE idMovie=?", (n20, mid))
    log("图片目录迁移: %s -> %s，搬移 %d 个文件、更新 %d 条引用" %
        (ART_DIR_OLD, ART_DIR, moved, fixed))
    return moved + fixed


def _cached_local(raw):
    """只查本地已有缓存（不发起下载），供 --dry-run 统计用。"""
    stem = os.path.join(ART_DIR, hashlib.md5(raw.encode("utf-8")).hexdigest())
    try:
        for p in glob.glob(stem + ".*"):
            if os.path.getsize(p) > 1024:
                return ensure_correct_ext(p)
    except Exception:
        pass
    return ""


def _host_of(url):
    try:
        return urllib.parse.urlparse(url).netloc.lower()
    except Exception:
        return ""


def _safe_materialize(raw, collect=None):
    """返回 (本地路径, 本次实际下载字节数)；新落盘路径追加到 collect。"""
    try:
        st = {"bytes": 0, "paths": collect if collect is not None else []}
        path = materialize(raw, st)
        return path, int(st.get("bytes", 0))
    except Exception as e:
        log("下图异常 %s: %s" % (str(raw)[:90], e), xbmc.LOGWARNING)
        return "", 0


def batch_materialize(urls, on_progress=None, collect=None):
    """并发下图 + 多张域名探测，返回 ({原URL: 本地路径}, 跳过的域名数)。

    同一个演员头像常被几十部影片引用，所以先去重；每个图床先分散试
    NORMALIZE_PROBE_N 张，只有全部失败才整组跳过。真机踩过坑：早期版本
    只试第一张，结果那一张刚好 404，导致 image.tmdb.org 整组 858 张被
    误判为「域名不可达」而一张没下。

    on_progress(done, total, ok, nbytes)：按时间节流回调（约 0.25s 一次，
    每完成一张都可能有变化），nbytes 是累计真正下载到的字节数，
    进度条据此显示「已下载 12.56 MB」，否则全库几百张图下一两分钟，
    用户会以为进程卡死。
    """
    urls = list(dict.fromkeys(urls))
    out = {}
    total = len(urls)
    if not urls:
        return out, 0
    done = 0
    nbytes = 0
    last_tick = [0.0]

    def _tick(force=False):
        if not on_progress:
            return
        now = time.time()
        if not force and now - last_tick[0] < PROGRESS_REFRESH_SEC:
            return
        last_tick[0] = now
        try:
            on_progress(done, total, len(out), nbytes)
        except Exception:
            pass

    groups = {}
    for u in urls:
        groups.setdefault(_host_of(u), []).append(u)

    probes = {}
    for h, g in groups.items():
        step = max(1, len(g) // NORMALIZE_PROBE_N)
        probes[h] = [g[min(i * step, len(g) - 1)]
                     for i in range(NORMALIZE_PROBE_N)]
    probe_list = list(dict.fromkeys(
        u for ps in probes.values() for u in ps))
    _tick(force=True)
    with ThreadPoolExecutor(max_workers=NORMALIZE_WORKERS) as ex:
        futs = {u: ex.submit(_safe_materialize, u, collect) for u in probe_list}
        for u, f in futs.items():
            try:
                res, nb = f.result()
            except Exception:
                res, nb = "", 0
            if res.startswith("/"):
                out[u] = res
                nbytes += nb
        done += len(probe_list)
        _tick(force=True)

    skipped = 0
    rest = []
    for h, g in groups.items():
        if any(out.get(u, "").startswith("/") for u in probes[h]):
            rest.extend(u for u in g if u not in out)
        else:
            skipped += 1
            log("图片域名暂不可达，本轮跳过落盘: %s（%d 张，探测 %d 张均失败）" %
                (h, len(g), len(probes[h])), xbmc.LOGWARNING)
    if rest:
        with ThreadPoolExecutor(max_workers=NORMALIZE_WORKERS) as ex:
            futs = {ex.submit(_safe_materialize, u, collect): u for u in rest}
            for fut in as_completed(futs):
                u = futs[fut]
                try:
                    res, nb = fut.result()
                except Exception:
                    res, nb = "", 0
                if res.startswith("/"):
                    out[u] = res
                    nbytes += nb
                done += 1
                _tick()
        _tick(force=True)
    return out, skipped


# ---------------------------------------------------------------------------
# 本次刮削范围（不扫全库）
# ---------------------------------------------------------------------------
def _actor_inner(val):
    """actor.art_urls 有裸 URL 与 <thumb>URL</thumb> 两种形态。"""
    s = str(val or "").strip()
    m = re.search(r"<thumb[^>]*>(.*?)</thumb>", s, re.IGNORECASE | re.DOTALL)
    if m:
        return m.group(1).strip(), True
    return s, False


def _wrap_actor_value(url, wrapped):
    return ("<thumb>%s</thumb>" % url) if wrapped else url


def build_scope(cur, items, full=False, new_ids=None):
    """本次新增条目的 art 拥有者集合；full=True 返回 None 表示全库。

    new_ids 不为 None 时以 autotmdb 传来的新增 ID 为唯一依据，不再从 items
    反推（items 本身也已经按这些 ID 取）。演员、导演、编剧、合集与剧集分集图
    仍要带上，否则本次刮削的导演照片会留在旧的 wsrv.nl 上；但分集图只取
    本次新增的 idEpisode，避免已有剧集新增一集时把整剧旧图也重写一遍。
    """
    if full:
        return None
    ep_ids = set()
    if new_ids is not None:
        ids_in = _parse_new_ids(new_ids)
        movie_ids = set(ids_in["movie"])
        tv_ids = set(ids_in["tvshow"])
        ep_ids = set(ids_in["episode"])
        if ep_ids:
            marks = ",".join("?" * len(ep_ids))
            try:
                for (sid,) in cur.execute(
                        "SELECT DISTINCT idShow FROM episode WHERE idEpisode IN (%s)" % marks,
                        list(ep_ids)):
                    if sid:
                        tv_ids.add(sid)
            except Exception:
                pass
    else:
        movie_ids = set(int(x["id"]) for x in items if x["kind"] == "movie")
        tv_ids = set(int(x["id"]) for x in items if x["kind"] == "tvshow")
    ids = movie_ids | tv_ids
    actor_ids = set()
    if ids:
        marks = ",".join("?" * len(ids))
        for tbl in ("actor_link", "director_link", "writer_link"):
            try:
                for (a,) in cur.execute(
                        "SELECT DISTINCT actor_id FROM %s WHERE media_id IN (%s)" %
                        (tbl, marks), list(ids)):
                    actor_ids.add(a)
            except Exception:
                pass
    set_ids, season_ids = set(), set()
    if movie_ids:
        marks = ",".join("?" * len(movie_ids))
        try:
            for (s,) in cur.execute(
                    "SELECT DISTINCT idSet FROM movie WHERE idMovie IN (%s) "
                    "AND idSet IS NOT NULL" % marks, list(movie_ids)):
                set_ids.add(s)
        except Exception:
            pass
    if tv_ids:
        marks = ",".join("?" * len(tv_ids))
        try:
            if new_ids is None:
                # 旧路径模式：拿整部剧的分集
                for (e,) in cur.execute(
                        "SELECT idEpisode FROM episode WHERE idShow IN (%s)" % marks,
                        list(tv_ids)):
                    ep_ids.add(e)
            for (s,) in cur.execute(
                    "SELECT idSeason FROM seasons WHERE idShow IN (%s)" % marks,
                    list(tv_ids)):
                season_ids.add(s)
        except Exception:
            pass
    return {"movie": movie_ids, "tvshow": tv_ids, "actor": actor_ids,
            "set": set_ids, "episode": ep_ids, "season": season_ids}


def _in_scope(scope, media_type, media_id):
    return scope is None or media_id in (scope.get(media_type) or ())


# ---------------------------------------------------------------------------
# 存量远程图统一：全部落盘
# ---------------------------------------------------------------------------
def normalize_remote_art(cur, dry_run=False, conn=None, scope=None, limit=0,
                         on_download=None, collect=None):
    """把 art 表里的远程图统一经巨库代理落盘，写回本地绝对路径。

    scope=None 表示全库（菜单「补齐全库图片」）；否则只处理本次路径涉及的
    art 拥有者。所有类型（海报、背景、clearlogo、演员头像、合集图…）一视同仁，
    不再保留 127.0.0.1 代理：落盘后 Kodi 直接读本地文件，插件停用也不会变死链。

    性能：先按原图 URL 去重（同一演员头像常被几十部影片引用），再并发下图，
    并按域名探测——某个图床取不到图时整组跳过，避免逐个等超时。
    on_download(done, total, ok, nbytes) 直接把 batch_materialize 的累计回调
    透传给进度条：张数 + 已下载流量，用户能看出进程在动。
    """
    rows = cur.execute(
        "SELECT art_id,url,type,media_type,media_id FROM art "
        "WHERE url LIKE 'http%'").fetchall()
    tasks, to_local, seen = [], [], set()
    already_local = {}
    for art_id, url, art_type, mt, mid in rows:
        if not _in_scope(scope, mt, mid):
            continue
        raw = unwrap_all_proxies(url)
        if not raw.startswith("http"):
            continue
        tasks.append((art_id, url, raw))
        if raw not in seen:
            seen.add(raw)
            cached = _cached_local(raw)
            if cached:
                # 已落盘的不占 --art-limit 配额，分批才能持续推进
                already_local[raw] = cached
            elif not limit or len(to_local) < limit:
                to_local.append(raw)

    local_map = dict(already_local)
    skipped_hosts = 0
    planned = len(to_local)
    if dry_run:
        for raw in to_local:
            # 占位串只用于演练计数，不会写库
            local_map[raw] = "juku-pending://" + hashlib.md5(
                raw.encode("utf-8")).hexdigest()
    elif to_local:
        got, skipped_hosts = batch_materialize(to_local, on_progress=on_download,
                                               collect=collect)
        local_map.update(got)
        planned = len(to_local) - len(got)

    rewritten = localized = 0
    mapping = {}
    for i, (art_id, url, raw) in enumerate(tasks):
        new = local_map.get(raw, "")
        if not new:
            new = proxy_url(raw)
        if new == url:
            continue
        rewritten += 1
        if new.startswith("/"):
            localized += 1
        mapping[url] = new
        if not dry_run:
            cur.execute("UPDATE art SET url=? WHERE art_id=?", (new, art_id))
        if conn is not None and not dry_run and (i + 1) % ART_COMMIT_EVERY == 0:
            conn.commit()
            cur.execute("BEGIN IMMEDIATE")

    if mapping and not dry_run:
        for mid, c08, c20 in cur.execute(
                "SELECT idMovie,c08,c20 FROM movie "
                "WHERE c08 LIKE '%http%' OR c20 LIKE '%http%'").fetchall():
            if scope is not None and mid not in scope["movie"]:
                continue
            n08 = apply_mapping(c08, mapping)
            n20 = apply_mapping(c20, mapping)
            if n08 != c08:
                cur.execute("UPDATE movie SET c08=? WHERE idMovie=?", (n08, mid))
            if n20 != c20:
                cur.execute("UPDATE movie SET c20=? WHERE idMovie=?", (n20, mid))
    log("存量远程图统一: 扫描 %d 条，改写 %d 条（落盘 %d）；"
        "待下图 %d 个 / 去重后 %d 个 URL，跳过不可用域名 %d 组" %
        (len(rows), rewritten, localized, planned, len(to_local), skipped_hosts))
    return rewritten, localized, local_map


def normalize_actor_urls(cur, dry_run=False, conn=None, scope=None,
                         local_map=None, limit=0):
    """同步修 actor.art_urls —— castphoto.py 读它给皮肤显示导演照片。

    真机实证：actor_id=3325（韦斯·安德森）的 art_urls 仍是裸 wsrv.nl URL，
    而 art 表里同一张图早已是巨库代理/本地文件；皮肤的 castphoto.py 用
    Skin.SetString(directorurl, ...) 直接把它交给 <texture>，于是 kodi.log
    里全是 SSL connect error(35)。所以必须单独维护这个字段。

    优先零下载复用 art 表里该演员已落盘的 thumb；其余复用本轮下载的
    local_map；最后才补下图。保持原有的 <thumb> 包装形态。
    """
    if not SYNC_ACTOR_ART_URLS:
        return 0, 0
    local_map = local_map if local_map is not None else {}
    art_local = {}
    try:
        for aid, u in cur.execute(
                "SELECT media_id,url FROM art "
                "WHERE media_type='actor' AND type='thumb' AND url LIKE '/%'"):
            art_local[aid] = ensure_correct_ext(u)   # 需要时补出正确后缀的副本
    except Exception:
        pass
    rows = cur.execute(
        "SELECT actor_id,art_urls FROM actor "
        "WHERE art_urls IS NOT NULL AND art_urls<>''").fetchall()
    todo = []
    for aid, val in rows:
        if scope is not None and aid not in scope["actor"]:
            continue
        inner, wrapped = _actor_inner(val)
        if inner.startswith("/"):
            todo.append((aid, val, wrapped, inner, inner, True))
            continue
        raw = unwrap_all_proxies(inner)
        if not raw.startswith("http"):
            continue
        todo.append((aid, val, wrapped, raw, art_local.get(aid, ""), False))

    pending = sorted(set(t[3] for t in todo
                         if not t[4].startswith("/") and not t[5]
                         and t[3] not in local_map))
    if limit:
        pending = pending[:limit]
    if pending and not dry_run:
        got, _skipped = batch_materialize(pending)
        local_map.update(got)

    changed = localized = reused = still_remote = 0
    for i, (aid, val, wrapped, key, direct, is_local) in enumerate(todo):
        if is_local:
            new_inner = ensure_correct_ext(key, write=not dry_run)
        else:
            new_inner = direct or local_map.get(key, "")
            if not new_inner:
                new_inner = proxy_url(key) if not dry_run else ""
        if not new_inner:
            continue
        if new_inner.startswith("/") and not dry_run and not is_local:
            new_inner = ensure_correct_ext(new_inner)
        new_val = _wrap_actor_value(new_inner, wrapped)
        if new_val == val:
            continue
        changed += 1
        if new_inner.startswith("/"):
            localized += 1
            if direct and not is_local:
                reused += 1
        else:
            still_remote += 1
        if not dry_run:
            cur.execute("UPDATE actor SET art_urls=? WHERE actor_id=?",
                        (new_val, aid))
        if conn is not None and not dry_run and (i + 1) % ART_COMMIT_EVERY == 0:
            conn.commit()
            cur.execute("BEGIN IMMEDIATE")
    log("actor.art_urls 统一: 扫描 %d 条，改写 %d 条（落盘 %d，"
        "零下载复用 art 表 %d，暂留代理 %d）" %
        (len(todo), changed, localized, reused, still_remote))
    return changed, localized


def repair_actor_urls(cur, dry_run=False):
    """--repair-only 时顺带修 actor.art_urls 里本地路径的后缀。"""
    n = 0
    for aid, val in cur.execute(
            "SELECT actor_id,art_urls FROM actor "
            "WHERE art_urls LIKE '%juku_art%'").fetchall():
        inner, wrapped = _actor_inner(val)
        if not inner.startswith("/"):
            continue
        fixed = ensure_correct_ext(inner, write=not dry_run)
        new = _wrap_actor_value(fixed, wrapped)
        if new == val:
            continue
        n += 1
        if not dry_run:
            cur.execute("UPDATE actor SET art_urls=? WHERE actor_id=?",
                        (new, aid))
    return n


def localize_all_art(cur, dry_run=False, limit=MAX_ART_LOCALIZE, conn=None):
    """可选：把 art 表里剩余远程图也全部落盘（--localize-remote，可 --art-limit 分批）。"""
    rows = cur.execute(
        "SELECT art_id,url FROM art "
        "WHERE url IS NOT NULL AND url <> '' AND url NOT LIKE '/%'").fetchall()
    if limit:
        rows = rows[:limit]
    if dry_run:
        log("远程图片落盘[演练]: 待处理 %d 条" % len(rows))
        return len(rows)
    raws = {}
    for art_id, url in rows:
        raw = unwrap_all_proxies(url)
        if raw.startswith("http"):
            raws.setdefault(raw, []).append(art_id)
    local_map, skipped = batch_materialize(list(raws))
    n = 0
    for i, (art_id, url) in enumerate(rows):
        local = local_map.get(unwrap_all_proxies(url), "")
        if local and local != url:
            cur.execute("UPDATE art SET url=? WHERE art_id=?", (local, art_id))
            n += 1
        if conn is not None and (i + 1) % ART_COMMIT_EVERY == 0:
            conn.commit()
            cur.execute("BEGIN IMMEDIATE")
    log("远程图片落盘: 待处理 %d 条（去重 %d 个 URL），成功 %d 条，跳过域名 %d 组" %
        (len(rows), len(raws), n, skipped))
    return n


def repair_local_art(cur, dry_run=False, on_progress=None):
    """修正历史落盘图片「后缀与真实编码不符」，并同步更新 art 表 / movie.c08,c20。

    旧版按 URL 后缀存盘，WebP 内容被存成 .jpg，Kodi 纹理解码器静默失败、
    皮肤显示空白。这里按文件头生成正确后缀的副本，再把所有引用指过去。

    性能：真机实测这台盒子上 stat 1897 个文件只要 0.1s，但 open+read 要 57s
    （每次 open 约 30ms），而校验结果对同一个文件永远不变。所以把「已验证合格」
    的文件记在 addon_data 的 json 里，键是路径、值是 mtime:size；下次只 stat
    比对，命中就跳过 open。文件被替换/重写后 mtime 变，仍会重新校验。
    on_progress(done, total) 让进度条在这段也有数字在动。
    """
    rows = cur.execute(
        "SELECT art_id,url FROM art WHERE url LIKE '/%'").fetchall()
    verified = _load_verify_cache()
    cache, replaced, fixed = {}, set(), 0
    total = len(rows)
    for i, (art_id, url) in enumerate(rows):
        if on_progress and (i % 100 == 0):
            try:
                on_progress(i, total)
            except Exception:
                pass
        if url not in cache:
            if _verified_ok(url, verified):
                cache[url] = url
            else:
                cache[url] = ensure_correct_ext(url, write=not dry_run)
                _remember_ok(cache[url], verified)
        new = cache[url]
        if new == url:
            continue
        fixed += 1
        first = new not in replaced
        if first:
            replaced.add(new)
        if dry_run:
            continue
        cur.execute("UPDATE art SET url=? WHERE art_id=?", (new, art_id))
        if first:
            cur.execute("UPDATE movie SET c08=replace(c08,?,?) WHERE c08 LIKE ?",
                        (url, new, "%" + url + "%"))
            cur.execute("UPDATE movie SET c20=replace(c20,?,?) WHERE c20 LIKE ?",
                        (url, new, "%" + url + "%"))
    if on_progress:
        try:
            on_progress(total, total)
        except Exception:
            pass
    if not dry_run:
        _save_verify_cache(verified)
    log("图片后缀修正: 检查 %d 条本地 art 引用，需修正 %d 条（涉及 %d 个文件）" %
        (len(rows), fixed, len(replaced)))
    return fixed


def _verify_cache_path():
    return os.path.join(ADDON_DATA_DIR, "jukuposter_art_verify.json")


def _load_verify_cache():
    try:
        with open(_verify_cache_path(), "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    return {}


def _save_verify_cache(data):
    try:
        if not os.path.isdir(ADDON_DATA_DIR):
            os.makedirs(ADDON_DATA_DIR, exist_ok=True)
        tmp = _verify_cache_path() + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, _verify_cache_path())
    except Exception as e:
        log("写图片校验缓存失败: %s" % e, xbmc.LOGWARNING)


def _stat_sign(path):
    try:
        st = os.stat(path)
        return "%d:%d" % (int(st.st_mtime), int(st.st_size))
    except Exception:
        return ""


def _verified_ok(path, verified):
    """路径 + mtime + size 与上次校验通过时一致，就不用再打开文件嗅探。

    演练（dry-run）同样复用缓存：只读校验不改库，没必要为了演练再花几十秒 open。
    """
    sign = verified.get(path)
    return bool(sign) and sign == _stat_sign(path)


def _remember_ok(path, verified):
    sign = _stat_sign(path)
    if sign:
        verified[path] = sign


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def parse_args(argv):
    opts = {"path": "", "dry_run": False, "all": False, "limit": MAX_ITEMS,
            "art_limit": MAX_ART_LOCALIZE, "detail": FETCH_MAIN_SITE_DETAIL,
            "localize_remote": LOCALIZE_ALL_ART, "normalize": NORMALIZE_REMOTE_ART,
            "migrate": MIGRATE_ART_DIR, "repair": REPAIR_ART_EXTENSIONS,
            "repair_only": False, "watch": False, "full_art": False,
            "art_only": False, "quiet": False,
            "watch_max_sec": WATCH_MAX_SEC}
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--path", "--limit", "--art-limit", "--watch-max-sec") and i + 1 < len(argv):
            key = {"--path": "path", "--limit": "limit",
                   "--art-limit": "art_limit",
                   "--watch-max-sec": "watch_max_sec"}[a]
            v = argv[i + 1]
            try:
                opts[key] = v if key == "path" else int(v)
            except ValueError:
                pass
            i += 2
            continue
        if a == "--dry-run":
            opts["dry_run"] = True
        if a == "--all":
            opts["all"] = True
        if a == "--full-art":
            # 菜单「调用巨库插件补齐全库图片」：全库存量远程图统一。
            # 只补图、不重新跑主站元数据匹配，避免重复刮削与覆盖已有海报。
            opts["full_art"] = True
            opts["art_only"] = True
            opts["all"] = True
            opts["normalize"] = True
            opts["localize_remote"] = False
        if a == "--art-only":
            opts["art_only"] = True
        if a == "--watch":
            # autotmdb 扫描期间后台并行、静默下图
            opts["watch"] = True
            opts["quiet"] = True
        if a == "--quiet":
            opts["quiet"] = True
        if a == "--detail":
            opts["detail"] = True
        if a == "--localize-remote":
            opts["localize_remote"] = True
        if a in ("--no-normalize", "--no-rewrite"):
            opts["normalize"] = False
        if a == "--no-migrate":
            opts["migrate"] = False
        if a == "--no-repair":
            opts["repair"] = False
        if a == "--repair-only":
            opts["repair_only"] = True
        i += 1
    return opts


def current_new_ids():
    """读 autotmdb 写入的「本次新增条目 ID」。

    返回 (是否启用 ID 模式, ID 字典)。属性为空表示老调用/全库补图，
    退回路径模式；属性存在（哪怕是 {}）表示明确用 ID 模式，本次没新增
    就什么都不处理，绝不退化成全库。
    """
    if not IN_KODI:
        return False, {}
    try:
        raw = xbmcgui.Window(10000).getProperty("jukuposter_new_ids") or ""
    except Exception:
        return False, {}
    if not raw:
        return False, {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return True, data
    except Exception as e:
        log("解析 jukuposter_new_ids 失败: %s" % e, xbmc.LOGWARNING)
    return False, {}


def current_path():
    """菜单弹窗后 ListItem 会丢，优先读 autotmdb 传过来的 Window property。"""
    if IN_KODI:
        try:
            p = xbmcgui.Window(10000).getProperty("jukuposter_path") or ""
            if p:
                return p
        except Exception:
            pass
        try:
            return xbmc.getInfoLabel("ListItem.FolderPath") or ""
        except Exception:
            return ""
    return ""


def cached_thumbnail_map():
    """Textures 库里已由 Kodi 下载/转码落地的巨库代理图 -> 本地缓存文件。"""
    out = {}
    for p in glob.glob("/storage/.kodi/userdata/Database/Textures*.db"):
        try:
            c = sqlite3.connect("file:" + p + "?mode=ro", uri=True, timeout=5)
            rows = c.execute(
                "SELECT url,cachedurl FROM texture "
                "WHERE url LIKE 'http://127.0.0.1:17654%'").fetchall()
            c.close()
        except Exception:
            continue
        for url, cached in rows:
            if not cached:
                continue
            f = os.path.join(USERDATA_THUMBS, str(cached).lstrip("/"))
            try:
                if os.path.exists(f) and os.path.getsize(f) > 1024:
                    out[url] = f
            except Exception:
                pass
    return out


def apply_mapping(s, mapping):
    if not s:
        return s
    for old, new in mapping.items():
        if old in s:
            s = s.replace(old, new)
    return s


def fallback_without_juku(db, opts):
    """巨库插件被禁用/未安装时的降级：清掉对 127.0.0.1:17654 的硬依赖。

    1) 已有 Kodi 纹理缓存的代理 URL -> 改指向 Thumbnails 里的本地缓存文件；
    2) 其余代理 URL -> 拆掉巨库/wsrv 前缀，还原成原始图片地址；
    3) 同步 movie.c08/c20 与 actor.art_urls（castphoto.py 显示导演照片靠它）。
    本地落盘图片、files/path/uniqueid 一律不动。
    """
    dry = opts["dry_run"]
    cache_map = cached_thumbnail_map() if FALLBACK_USE_TEXTURE_CACHE else {}
    log("巨库插件不可用，进入无巨库降级；可用纹理缓存 %d 张" % len(cache_map))
    conn = None
    last_exc = None
    cached_hits = restored = nfo_fixed = 0
    for attempt in range(3):
        cached_hits = restored = nfo_fixed = 0
        try:
            conn = sqlite3.connect(db, timeout=60)
            conn.execute("PRAGMA busy_timeout=60000")
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            rows = cur.execute(
                "SELECT art_id,url FROM art WHERE url LIKE 'http%'").fetchall()
            mapping = {}
            for art_id, url in rows:
                if url not in mapping:
                    if url in cache_map:
                        mapping[url] = (cache_map[url], "cached")
                    else:
                        raw = unwrap_all_proxies(url)
                        mapping[url] = (raw if raw.startswith("http") else "", "raw")
                new, how = mapping[url]
                if not new or new == url:
                    continue
                if how == "cached":
                    cached_hits += 1
                else:
                    restored += 1
                cur.execute("UPDATE art SET url=? WHERE art_id=?", (new, art_id))

            meaningful = {u: n for u, (n, _h) in mapping.items() if n and n != u}
            for mid, c08, c20 in cur.execute(
                    "SELECT idMovie,c08,c20 FROM movie "
                    "WHERE c08 LIKE '%http%' OR c20 LIKE '%http%'").fetchall():
                n08 = apply_mapping(c08, meaningful)
                n20 = apply_mapping(c20, meaningful)
                if n08 != c08:
                    cur.execute("UPDATE movie SET c08=? WHERE idMovie=?", (n08, mid))
                    nfo_fixed += 1
                if n20 != c20:
                    cur.execute("UPDATE movie SET c20=? WHERE idMovie=?", (n20, mid))
                    nfo_fixed += 1

            # actor.art_urls 也必须一起降级：castphoto.py 直接读它给皮肤显示
            # 导演照片，若残留 127.0.0.1:17654（插件停用时是死端口）或
            # wsrv.nl，导演照片依旧全白。已落盘的本地路径保持不动。
            for aid, val in cur.execute(
                    "SELECT actor_id,art_urls FROM actor "
                    "WHERE art_urls IS NOT NULL AND art_urls<>''").fetchall():
                inner, wrapped = _actor_inner(val)
                if inner.startswith("/"):
                    continue
                raw = unwrap_all_proxies(inner)
                if not raw.startswith("http"):
                    continue
                new_inner = cache_map.get(inner, "") or raw
                new_val = _wrap_actor_value(new_inner, wrapped)
                if new_val == val:
                    continue
                restored += 1
                cur.execute("UPDATE actor SET art_urls=? WHERE actor_id=?",
                            (new_val, aid))

            if dry:
                conn.rollback()
            else:
                conn.commit()
            conn.close()
            conn = None
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            try:
                if conn:
                    conn.rollback()
                    conn.close()
            except Exception:
                pass
            conn = None
            if "locked" in str(e).lower() and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            break
    if last_exc is not None:
        log("无巨库降级写库失败: %s\n%s" % (last_exc, traceback.format_exc()),
            xbmc.LOGERROR)
        notify("图片下载", "写库失败: %s" % last_exc, True, 8000)
        return 0
    msg = ("%s巨库插件不可用：复用本地纹理缓存 %d 条、还原代理前缀 %d 条、"
           "NFO 字段 %d 处；已落盘本地图未动。图片改由 Kodi 按原地址自行下图，"
           "外网不通时仍可能空白" %
           ("[演练] " if dry else "", cached_hits, restored, nfo_fixed))
    log(msg)
    notify("图片下载", msg)
    if IN_KODI and not dry:
        try:
            xbmc.executebuiltin("Container.Refresh")
        except Exception:
            pass
    return cached_hits + restored


def repair_only(db, dry_run=False):
    """只修历史图片后缀：不访问主站、不依赖巨库 daemon。"""
    conn = None
    last_exc = None
    fixed = 0
    for attempt in range(3):
        try:
            conn = sqlite3.connect(db, timeout=60)
            conn.execute("PRAGMA busy_timeout=60000")
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            migrate_art_dir(cur, dry_run=dry_run)
            fixed = repair_local_art(cur, dry_run=dry_run)
            fixed += repair_actor_urls(cur, dry_run=dry_run)
            if dry_run:
                conn.rollback()
            else:
                conn.commit()
            conn.close()
            conn = None
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            try:
                if conn:
                    conn.rollback()
                    conn.close()
            except Exception:
                pass
            conn = None
            if "locked" in str(e).lower() and attempt < 2:
                time.sleep(3 * (attempt + 1))
                continue
            break
    if last_exc is not None:
        log("后缀修正写库失败: %s\n%s" % (last_exc, traceback.format_exc()),
            xbmc.LOGERROR)
        notify("图片修正", "写库失败: %s" % last_exc, True, 8000)
        return 0
    msg = ("%s修正 %d 条本地图片引用；Kodi 需重进一次视频库（或重启）才会重读 art 表" %
           ("[演练] " if dry_run else "", fixed))
    log(msg)
    notify("图片修正", msg)
    if IN_KODI and not dry_run:
        try:
            xbmc.executebuiltin("Container.Refresh")
        except Exception:
            pass
    return fixed


def run_pass(items, opts, db, quiet=False, scope=None, new_ids=None):
    """对一批条目做主站大库匹配 + 下图 + 写库，返回 (日志摘要, 界面摘要)。

    quiet=True 时全程静默（无进度条/通知/结果窗口）。
    scope=None 表示全库统一处理；new_ids 不为 None 时按本次新增 ID 派生
    精确的 art 拥有者范围，不碰 files / path / uniqueid，播放路径不变。
    """
    progress = make_progress()
    progress.create(PROGRESS_TITLE, "正在提交图片元数据请求…")
    t0 = time.time()
    accepted = {}

    # 进度条百分比分工：匹配 0→PCT_MATCH，下载 PCT_MATCH→PCT_DL_END，
    # 大图缩小 PCT_DL_END→PCT_COMPACT_END，图片校验 PCT_COMPACT_END→99，100% 收尾。
    # 全库补图（art_only）没有匹配阶段，下载直接从 0 开始。
    PCT_MATCH = 0 if opts.get("art_only") else 35
    PCT_DL_END = 85
    PCT_COMPACT_END = 97
    new_paths = []                    # 本轮真正新下载的本地文件，交给大图缩小
    dl_stat = {"bytes": 0, "paths": new_paths}

    def _dl_progress(done, total, ok, nbytes=0):
        """下载阶段按时间节流刷新，累计流量与张数一起在涨，用户能看出没卡死。"""
        span = max(1, PCT_DL_END - PCT_MATCH)
        pct = PCT_MATCH + int(span * min(done, total) / max(total, 1))
        total_bytes = dl_stat.get("base", 0) + nbytes
        dl_stat["last"] = nbytes
        progress.update(pct, PROGRESS_TITLE,
                        "已下载 %s（%d 张）｜ 已完成 %d/%d" %
                        (fmt_size(total_bytes), ok, done, total))

    def _compact_progress(done, total, shrunk):
        """大图缩小阶段逐张刷新，避免几十秒静止看起来像卡死。"""
        pct = PCT_DL_END + int((PCT_COMPACT_END - PCT_DL_END) *
                               min(done, total) / max(total, 1))
        progress.update(pct, PROGRESS_TITLE,
                        "正在缩小大图 %d/%d ｜已缩小 %d 张" %
                        (done, total, shrunk))

    # 阶段 0：只有 IMDB ID 的条目先反查成 TMDB ID，才能享受阶段 A 的精准命中
    if RESOLVE_IMDB_TO_TMDB:
        only_imdb = [it for it in items if not it["tmdb_id"] and it["imdb_id"]]
        if only_imdb:
            log("阶段0：%d 个条目只有 IMDB ID，反查 TMDB ID" % len(only_imdb))
            for it in only_imdb:
                tid = resolve_imdb_to_tmdb(it["imdb_id"], it["kind"])
                if tid:
                    it["tmdb_id"] = tid
                    log("  %s -> tmdb_id=%s (%s)" %
                        (it["imdb_id"], tid, it["title"]))

    # 阶段 A：TMDB ID 精准命中即采用。ID 唯一确定影片，不再比片名/年份；
    # 只有 ID 没找到影片（无 ID / 反查失败 / matched=false / 非 ID 命中）
    # 的条目才会落到阶段 B。
    id_items = [it for it in items if it["tmdb_id"] > 0]
    r1 = batch_match(id_items, use_ids=True)
    log("阶段A(ID精准)：提交 %d，返回 %d，耗时 %.2fs" %
        (len(id_items), len(r1), time.time() - t0))
    for it in id_items:
        res = r1.get(it["key"])
        ok, why = id_match_ok(it, res)
        if ok:
            accepted[it["key"]] = (res, "ID精准")
        else:
            log("ID 未找到影片: %s (%s) tmdb=%s -> %s" %
                (it["title"], it["year"], it["tmdb_id"], why))

    # 阶段 B：两个 ID 都没成功找到影片，才用 autotmdb 刮削出的
    # 「标准片名 + 年份」去主站大库重新匹配（主站这一轮不校验年份，本地把住）。
    fallback = [it for it in items if it["key"] not in accepted]
    r2 = {}
    if fallback:
        log("阶段B(标准片名+年份)：%d 个 ID 未命中的条目" % len(fallback))
        fb_items = []
        for it in fallback:
            it2 = dict(it)
            it2["tmdb_id"] = 0
            it2["imdb_id"] = ""
            fb_items.append(it2)
        r2 = batch_match(fb_items, use_ids=False)
        saved = 0
        for it2 in fb_items:
            res2 = r2.get(it2["key"])
            ok2, why2 = title_match_ok(it2, res2)
            if ok2:
                accepted[it2["key"]] = (res2, "片名+年份")
                saved += 1
                log("片名命中: %s (%s) -> %s" %
                    (it2["title"], it2["year"], (res2.get("video") or {}).get("title")))
            else:
                log("未采用: %s (%s) -> %s" % (it2["title"], it2["year"], why2))
        log("阶段B 命中 %d 个，最终可采用 %d / %d" %
            (saved, len(accepted), len(items)))

    if not opts.get("art_only") and not r1 and not r2:
        # 主站不可达时仍继续走后面的「存量远程图统一处理」：
        # 图片代理是 daemon 本地能力，不依赖主站元数据接口。
        log("主站元数据大库未返回任何结果（主站不可达或会话刷新失败）；"
            "本轮仍继续统一处理存量远程图片", xbmc.LOGWARNING)

    hits = images = misses = text_fills = rewritten = localized = repaired = 0
    migrated = norm_localized = actor_changed = actor_local = 0
    details = []
    conn = None
    last_exc = None
    # Kodi 运行时会短暂占用视频库；显式 BEGIN IMMEDIATE 拿写锁并重试，
    # 避免 WAL 下读事务升级写事务时的 SQLITE_BUSY_SNAPSHOT 立刻报错。
    for attempt in range(3):
        hits = images = misses = text_fills = rewritten = localized = repaired = 0
        migrated = norm_localized = actor_changed = actor_local = 0
        compacted = freed = 0
        del new_paths[:]               # 重试时重新收集本次新下的文件
        dl_stat["bytes"] = 0
        dl_stat.pop("base", None)
        dl_stat.pop("last", None)
        details = []
        try:
            conn = sqlite3.connect(db, timeout=60)
            conn.execute("PRAGMA busy_timeout=60000")
            cur = conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            for idx, it in enumerate(items):
                hit = accepted.get(it["key"])
                if not hit:
                    misses += 1
                    log("未采用: %s (%s) -> 主站大库无可信匹配" %
                        (it["title"], it["year"]))
                else:
                    res, tag = hit
                    meta = site_meta(it, res, with_detail=opts["detail"])
                    hits += 1
                    arts = main_site_arts(meta, dry_run=opts["dry_run"],
                                          stat=dl_stat)
                    if not opts["dry_run"]:
                        for t, u in arts.items():
                            if u:
                                upsert_art(cur, it["id"], it["kind"], t, u)
                                images += 1
                        if it["kind"] == "movie":
                            fix_nfo_art(cur, it["id"], arts)
                        text_fills += fill_text(cur, it["kind"], it["id"], meta)
                    else:
                        images += len(arts)
                    if len(details) < 5:
                        details.append("%s(%s) -> 主站 %s [%s/%s/%s] poster=%s" %
                                       (it["title"], it["year"], meta["title"],
                                        tag, meta["match_type"], meta["video_id"],
                                        str(arts.get("poster", ""))[-52:]))
                    log("命中[%s] %s (%s) -> 主站 %s (%s) type=%s poster=%s" %
                        (tag, it["title"], it["year"], meta["title"], meta["year"],
                         meta["match_type"], meta["poster_url"]))
                if not opts["dry_run"] and (idx + 1) % COMMIT_EVERY == 0:
                    conn.commit()
                    cur.execute("BEGIN IMMEDIATE")
                if idx % 5 == 0 or idx == len(items) - 1:
                    progress.update(int((idx + 1) * PCT_MATCH / max(1, len(items))),
                                    PROGRESS_TITLE,
                                    "%d/%d 部 ｜已匹配 %d ｜已下载 %s" %
                                    (idx + 1, len(items), hits,
                                     fmt_size(dl_stat["bytes"])))

            # 1) 旧目录图片迁到 Thumbnails/juku_art
            if opts["migrate"]:
                progress.update(PCT_MATCH, PROGRESS_TITLE, "正在整理图片目录…")
                migrated = migrate_art_dir(cur, dry_run=opts["dry_run"])
            # 2) 本次路径（--full-art 时全库）的存量远程图统一落盘
            if opts["normalize"]:
                progress.update(PCT_MATCH, PROGRESS_TITLE, "正在统计待下载的图片…")
                dl_stat["base"] = dl_stat["bytes"]   # 累计量接着主站下图继续涨
                sc = scope if scope is not None else (
                    None if opts["full_art"] else build_scope(cur, items, new_ids=new_ids))
                rewritten, norm_localized, local_map = normalize_remote_art(
                    cur, dry_run=opts["dry_run"], conn=conn, scope=sc,
                    limit=opts["art_limit"] if opts["full_art"] else 0,
                    on_download=_dl_progress, collect=new_paths)
                # 3) actor.art_urls 默认不再处理：皮肤的 castphoto.py 已改为
                #    优先读 art 表 actor thumb（本地路径优先），art_urls 只当兜底。
                #    保留开关，个别皮肤仍读旧字段时可改回 True。
                if SYNC_ACTOR_ART_URLS:
                    actor_changed, actor_local = normalize_actor_urls(
                        cur, dry_run=opts["dry_run"], conn=conn, scope=sc,
                        local_map=local_map,
                        limit=opts["art_limit"] if opts["full_art"] else 0)
                else:
                    log("跳过 actor.art_urls 同步（castphoto.py 已以 art 表为准）")
                progress.update(PCT_DL_END, PROGRESS_TITLE,
                                "已下载 %s ｜ 写入 %d 张图、改写 %d 条引用" %
                                (fmt_size(dl_stat.get("base", 0) +
                                          dl_stat.get("last", 0)),
                                 norm_localized, rewritten))
                log("存量远程图统一: 改写 %d 条、落盘 %d 张；"
                    "actor.art_urls 改写 %d 条(落盘 %d)" %
                    (rewritten, norm_localized, actor_changed, actor_local))
            # 4) 可选：把剩余远程图也全部落盘（分批，--localize-remote）
            if opts["localize_remote"]:
                progress.update(PCT_DL_END, PROGRESS_TITLE, "正在下载剩余远程图片…")
                localized = localize_all_art(cur, dry_run=opts["dry_run"],
                                             limit=opts["art_limit"], conn=conn)
            # 5) 大图缩小：日常只处理本次下载的图；--full-art 扫整个 juku_art 目录，
            #    仍 >1MB 的循环等比缩 10% 直到达标。路径不变，art 表无需改。
            compacted = freed = 0
            if not opts["dry_run"]:
                targets = (glob.glob(os.path.join(ART_DIR, "*.*"))
                           if opts["full_art"] else new_paths)
                if targets:
                    progress.update(PCT_DL_END, PROGRESS_TITLE,
                                    "正在检查大图，共 %d 张…" % len(targets))
                    compacted, freed = compact_images(
                        targets, full=bool(opts["full_art"]),
                        on_progress=_compact_progress)
                    progress.update(PCT_COMPACT_END, PROGRESS_TITLE,
                                    "已缩小 %d 张大图，省下 %s" %
                                    (compacted, fmt_size(freed)))
            # 6) 修正历史落盘图片后缀与内容不符
            if opts["repair"]:
                def _repair_progress(done, total,
                                     lo=PCT_COMPACT_END + 1, hi=99):
                    pct = lo + int((hi - lo) * done / max(total, 1))
                    progress.update(pct, PROGRESS_TITLE,
                                    "正在校验本地图片 %d/%d …" % (done, total))
                repaired = repair_local_art(cur, dry_run=opts["dry_run"],
                                            on_progress=_repair_progress)
                if SYNC_ACTOR_ART_URLS:
                    repaired += repair_actor_urls(cur, dry_run=opts["dry_run"])
            if opts["dry_run"]:
                conn.rollback()
            else:
                conn.commit()
            conn.close()
            conn = None
            last_exc = None
            break
        except Exception as e:
            last_exc = e
            try:
                if conn:
                    conn.rollback()
                    conn.close()
            except Exception:
                pass
            conn = None
            if "locked" in str(e).lower() and attempt < 2:
                wait = 3 * (attempt + 1)
                log("Kodi 正在占用视频库，%d 秒后重试（%d/3）" %
                    (wait, attempt + 1), xbmc.LOGWARNING)
                time.sleep(wait)
                continue
            break
    if last_exc is not None:
        progress.close()
        log("写库失败: %s\n%s" % (last_exc, traceback.format_exc()),
            xbmc.LOGERROR)
        notify("图片元数据", "写库失败: %s" % last_exc, True, 8000)
        return "", ""

    progress.update(100, PROGRESS_TITLE, "处理完成")
    progress.close()

    for d in details:
        log("   " + d)
    total_bytes = dl_stat.get("base", 0) + dl_stat.get("last", 0)
    if not total_bytes:
        total_bytes = dl_stat.get("bytes", 0)
    compact_note = ("大图缩小 %d 张(省下 %s)" %
                    (compacted, fmt_size(freed))) if compacted else ""
    if opts.get("art_only"):
        msg = ("全库图片补齐：存量远程图统一 %d 条(落盘 %d)、"
               "actor.art_urls %d 条(落盘 %d)、目录迁移 %d 条、"
               "后缀修正 %d 条%s ｜耗时 %.1fs" %
               (rewritten, norm_localized, actor_changed, actor_local,
                migrated, repaired, "、" + compact_note if compact_note else "",
                time.time() - t0))
    else:
        msg = ("共 %d 个条目：主站命中 %d、未采用 %d；主站下图 %d 张、"
               "存量远程图统一 %d 条(落盘 %d)、actor.art_urls %d 条(落盘 %d)、"
               "目录迁移 %d 条、剩余远程图落盘 %d 张、后缀修正 %d 条、"
               "补全 %d 个文字字段%s ｜耗时 %.1fs" %
               (len(items), hits, misses, images, rewritten, norm_localized,
                actor_changed, actor_local, migrated, localized, repaired,
                text_fills, "、" + compact_note if compact_note else "",
                time.time() - t0))
    if opts["dry_run"]:
        msg = "[演练] " + msg
    log(msg)
    # 外部进程直接改 SQLite，Kodi 不会热加载 art 表；非静默时刷新一次容器。
    if IN_KODI and not opts["dry_run"] and not quiet:
        try:
            xbmc.executebuiltin("Container.Refresh")
        except Exception:
            pass
    brief = _brief_summary(items, opts, hits, misses, images,
                           norm_localized, time.time() - t0, total_bytes,
                           compacted, freed)
    return msg, brief


def _brief_summary(items, opts, hits, misses, images, localized, cost,
                   total_bytes=0, compacted=0, freed=0):
    """给普通用户看的两三行结果，不提插件名、不列内部字段。"""
    secs = ("%.0f 秒" % cost) if cost < 60 else ("%.1f 分钟" % (cost / 60.0))
    shrink = ("已缩小 %d 张大图，省下 %s" %
              (compacted, fmt_size(freed))) if compacted else ""
    if opts.get("art_only"):
        n = images + localized
        if n == 0 and not shrink:
            return "全库图片已是最新，无需再下载\n耗时 %s" % secs
        if n == 0:
            return "%s\n耗时 %s" % (shrink, secs)
        parts = []
        if localized:
            parts.append("其中 %d 张保存到本地" % localized)
        if total_bytes:
            parts.append("本次下载 %s" % fmt_size(total_bytes))
        if shrink:
            parts.append(shrink)
        tail = ("，" + "，".join(parts)) if parts else ""
        return ("已为全库补齐图片：更新 %d 张海报/背景/头像%s\n耗时 %s" %
                (n, tail, secs))
    lines = ["本次共处理 %d 部影片/剧集，成功匹配 %d 部" %
             (len(items), hits)]
    if images:
        line = "下载并写入海报、背景、演员头像等图片 %d 张" % images
        if total_bytes:
            line += "（共 %s）" % fmt_size(total_bytes)
        lines.append(line)
    if shrink:
        lines.append(shrink)
    if misses:
        lines.append("%d 部没有找到可信的图片信息，已保留原有图片" % misses)
    lines.append("耗时 %s" % secs)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 后台并行模式（--watch）
# ---------------------------------------------------------------------------
def _watch_done():
    if not IN_KODI:
        return False
    try:
        return xbmcgui.Window(10000).getProperty("jukuposter_watch_done") == "1"
    except Exception:
        return False


def _scan_dialog_visible():
    if not IN_KODI:
        return False
    try:
        return bool(xbmc.getCondVisibility(
            "Window.IsVisible(extendedprogressdialog)"))
    except Exception:
        return False


def _identified(it):
    """scraper 是否已写完这部影片：有 TMDB/IMDB ID 才算识别完成。

    太早抓到只有片名的半成品记录会走「片名+年份」轮，容易错配；
    watch 模式宁可等下一个轮询周期。
    """
    return bool(it["tmdb_id"] or it["imdb_id"])


def watch_mode(db, opts):
    """[已停用] 扫描期间后台静默轮训下图，会和 Kodi scraper 抢写锁，故不再使用。

    保留仅为兼容旧调用：autotmdb 现在等刮削结束后直接 RunScript 单次运行。
    """
    path = opts["path"] or current_path()
    if not daemon_ready():
        if FALLBACK_WITHOUT_JUKU and not juku_addon_available():
            log("巨库插件未安装或已禁用，先提示用户，再走无巨库降级")
            notify("图片下载", NO_JUKU_HINT, False, 10000, force=True)
            fallback_without_juku(db, opts)
        else:
            log(NO_JUKU_HINT + "（守护进程未就绪，本次未改动图片）")
        return
    log("后台并行模式启动，路径=%s  轮询=%ds  批触发=%d部/%ds" %
        (path or "<全库>", WATCH_POLL_SEC, WATCH_BATCH_MIN, WATCH_FLUSH_SEC))

    started = time.time()
    first_seen = {}
    processed = set()
    last_flush = started
    last_new = started
    ever_scanning = False
    passes = 0
    opts = dict(opts)
    opts["localize_remote"] = False
    opts["normalize"] = NORMALIZE_REMOTE_ART

    while True:
        now = time.time()
        done = _watch_done()
        visible = _scan_dialog_visible()
        if visible:
            ever_scanning = True

        try:
            conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=15)
            conn.execute("PRAGMA busy_timeout=15000")
            items = collect_items(conn, path)
            conn.close()
        except Exception as e:
            log("后台轮训读取视频库失败: %s" % e, xbmc.LOGWARNING)
            items = []

        candidates = [x for x in items if _identified(x)]
        for it in candidates:
            first_seen.setdefault(it["key"], now)
            last_new = now if it["key"] not in processed else last_new
        ready = [x for x in candidates
                 if x["key"] not in processed
                 and now - first_seen.get(x["key"], now) >= WATCH_SETTLE_SEC]

        if ready and (len(ready) >= WATCH_BATCH_MIN
                      or now - last_flush >= WATCH_FLUSH_SEC
                      or done):
            batch = ready[:WATCH_MAX_BATCH]
            log("后台第 %d 批：%d 个条目（累计已处理 %d）" %
                (passes + 1, len(batch), len(processed)))
            # 目录迁移/后缀体检只需第一批做一次（幂等，但会扫全表）
            batch_opts = dict(opts)
            if passes > 0:
                batch_opts["migrate"] = False
                batch_opts["repair"] = False
            try:
                run_pass(batch, batch_opts, db, quiet=True)
            except Exception as e:
                log("后台批次失败: %s\n%s" % (e, traceback.format_exc()),
                    xbmc.LOGERROR)
            processed.update(x["key"] for x in batch)
            passes += 1
            last_flush = time.time()

        # 收尾：收到完成信号且没有待处理条目 -> 再等一小段时间让 scraper 写完后退出
        if done and not ready:
            time.sleep(WATCH_FINAL_WAIT_SEC)
            try:
                conn = sqlite3.connect("file:" + db + "?mode=ro", uri=True, timeout=15)
                final_items = collect_items(conn, path)
                conn.close()
            except Exception:
                final_items = []
            # 收尾时 scraper 已结束，不再要求必须有 ID：没识别出来的条目
            # 也交给「标准片名 + 年份」轮最后试一次主站大库
            tail = [x for x in final_items if x["key"] not in processed]
            if tail:
                log("后台收尾补跑 %d 个条目" % len(tail))
                tail_opts = dict(opts)
                if passes > 0:
                    tail_opts["migrate"] = False
                    tail_opts["repair"] = False
                try:
                    run_pass(tail[:WATCH_MAX_BATCH], tail_opts, db, quiet=True)
                except Exception as e:
                    log("后台收尾失败: %s" % e, xbmc.LOGERROR)
            break

        max_sec = opts.get("watch_max_sec", WATCH_MAX_SEC)
        if now - started > max_sec:
            log("后台并行模式达到总超时 %ds，退出" % max_sec)
            break
        if ever_scanning and not visible and not done \
                and time.time() - last_new > WATCH_IDLE_SEC:
            log("扫描进度窗口已关闭且 %ds 无新增，后台脚本退出" % WATCH_IDLE_SEC)
            break
        time.sleep(WATCH_POLL_SEC)

    log("后台并行模式结束：共 %d 批、处理 %d 个条目、耗时 %.1fs" %
        (passes, len(processed), time.time() - started))
    if IN_KODI:
        try:
            # 外部改库 Kodi 不热加载，最后统一刷新一次
            if not opts["dry_run"]:
                xbmc.executebuiltin("Container.Refresh")
            xbmcgui.Window(10000).setProperty('jukuposter_watch_done', '')
        except Exception:
            pass


def main():
    opts = parse_args(sys.argv[1:])
    # 日常刮削与菜单「补齐全库图片」都走前台：有进度条 + 完成后的结果窗口。
    # 只有显式 --quiet（旧的 --watch 后台模式）才完全静默。
    set_quiet(opts["quiet"])
    has_new_ids, new_ids = current_new_ids()
    if opts["all"]:
        # 显式 --all / --full-art 是全库操作，忽略刮削留下的新增 ID 属性
        has_new_ids, new_ids = False, {}
    db = get_video_db()
    if not db:
        notify("图片元数据", "找不到 Kodi 视频数据库", True, 8000)
        return
    if opts["repair_only"]:
        return repair_only(db, opts["dry_run"])
    if opts["watch"]:
        return watch_mode(db, opts)

    path = opts["path"] or current_path()
    if not path and not opts["all"] and IN_KODI:
        try:
            fp = xbmc.getInfoLabel("ListItem.FileNameAndPath") or ""
            if fp:
                path = os.path.dirname(fp.replace("\\", "/"))
        except Exception:
            pass
    if not path and not opts["all"] and not has_new_ids:
        notify("图片元数据",
               "无法获取目标文件夹路径，已取消本次处理（避免误扫全库）",
               True, 8000)
        return

    if not daemon_ready():
        # 调用巨库插件未成功：先给出安装/启用建议，再按既定方案降级。
        if FALLBACK_WITHOUT_JUKU and not juku_addon_available():
            log("巨库插件未安装或已禁用，先提示用户，再走无巨库降级")
            notify("图片下载", NO_JUKU_HINT, False, 10000, force=True)
            return fallback_without_juku(db, opts)
        notify("图片下载",
               NO_JUKU_HINT + " 本次未改动图片，可稍后重试。",
               True, 10000, force=True)
        return

    if has_new_ids:
        ni = _parse_new_ids(new_ids)
        log("本次新增 ID 模式：电影 %d / 剧集 %d / 分集 %d（路径仅作记录：%s）" %
            (len(ni["movie"]), len(ni["tvshow"]), len(ni["episode"]),
             path or "<无>"))
    log("目标=%s  视频库=%s  dry_run=%s  全库补齐=%s  仅补图=%s" %
        (path or "<全库>", db, opts["dry_run"], opts["full_art"],
         opts["art_only"]))
    if opts["art_only"]:
        # 菜单「补齐全库图片」只统一图片 URL，不重新匹配主站元数据、不覆盖已有海报
        items = []
        log("仅补齐图片模式：跳过主站元数据匹配")
    else:
        conn = sqlite3.connect(db, timeout=15)
        conn.execute("PRAGMA busy_timeout=15000")
        if has_new_ids:
            # 只认本次新增 ID，目录路径再宽也不参与过滤
            items = collect_items(conn, None, new_ids=new_ids)
        else:
            items = collect_items(conn, "" if opts["all"] else path)
        conn.close()
        if opts["limit"]:
            items = items[:opts["limit"]]
        if not items:
            if has_new_ids:
                notify("图片元数据", "本次没有新增条目，跳过图片下载")
            else:
                notify("图片元数据", "该路径下没有已入库的影片/剧集条目", True, 8000)
            return
        log("从 Kodi 库读到 %d 个条目（电影 %d / 剧集 %d）" %
            (len(items), sum(1 for x in items if x["kind"] == "movie"),
             sum(1 for x in items if x["kind"] == "tvshow")))

    msg, brief = run_pass(items, opts, db, quiet=_QUIET,
                          new_ids=new_ids if has_new_ids else None)
    if not msg:
        return
    if _QUIET:
        return                       # 后台静默：不弹通知、不弹结果窗口
    notify("图片下载完成", brief.split("\n")[0])
    if IN_KODI and not opts["dry_run"]:
        try:
            title = "图片补齐完成" if opts.get("art_only") else RESULT_TITLE
            xbmcgui.Dialog().ok(title, brief)
        except Exception:
            pass


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log("脚本异常: %s\n%s" % (e, traceback.format_exc()), xbmc.LOGERROR)
        try:
            notify("图片下载", "脚本异常: %s" % e, True, 8000)
        except Exception:
            pass
