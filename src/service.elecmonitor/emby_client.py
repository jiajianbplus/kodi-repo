# -*- coding: utf-8 -*-
"""Emby 服务器客户端（3.45）—— 顶栏 Emby 入口的全部后端逻辑。

职责：
  1. 图片**不落盘**（用户 2026-12-07 定稿）：collector 只做透明代理，把 Emby 的
     图片字节转发给面板；缓存交给客户端（浏览器 / WebView / App 的 HTTP 缓存，
     响应带 Cache-Control）。用户在 Emby 端改过海报 → ImageTag 变 → URL 变 →
     客户端自动拉新图，永远不会有旧图残留，也无需任何清理线程。
  2. 首页行数据（views / 继续观看 / 各库最新，几 KB JSON）在内存+落盘缓存，
     点开 Emby 入口时前端 POST /api/emby/sync 触发全量刷新（后台线程）。
  3. 列表/详情/演职人员/相似推荐全部来自 Emby 真实接口，不做任何本地拼凑。
  4. 令牌只存在后端 emby.json，前端永远拿不到 api_key；播放由后端拼好直链后
     直接交给 Kodi（Player.Open），直链也不经过前端。

配置：emby.json 与 xiaoi.json 同目录（4.8 起在运行时数据目录 addon_data，zip 升级不丢），字段：
  {"server": "http://<服务器IP>:8096", "token": "...", "user_id": "...", "user": "..."}

线程模型：sync 在后台线程跑（_SYNC_STATE 持锁），HTTP 线程只读状态，不阻塞。
"""

import json
import os
import socket
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

import data_dir                       # 4.8：运行时数据在 addon_data，zip 升级不再丢

CONF_PATH = os.environ.get("ELEC_EMBY_CONF") or data_dir.get("emby.json")
HOME_CACHE = data_dir.get("emby_home.json")

DETAIL_TTL_S = 300                     # 详情/演职人员缓存秒数（进详情页时如果太旧就重拉）
SYNC_ONCE_S = 15                       # 两次 sync 最小间隔（防手速连点）

_LOCK = threading.Lock()
_BUILD_LOCK = threading.Lock()         # _sync_once 串行化（防并发全量构建打重服务器）
_REBUILD_LAST = 0.0                    # 上次「已看/收藏变更 → 后台重建首页」时刻
_STATUS = {"ts": 0.0, "ok": False, "logged_in": False, "user": "", "server": "", "error": ""}
_HOME = {"ts": 0.0, "data": None}      # 内存里的首页数据（views/resume/latest）
_DETAIL = {}                           # item_id -> {"ts":…, "data":…}（含 Similar/People）
_SYNC_STATE = {"running": False, "last_ok": 0.0, "last_err": "", "progress": ""}
_LAST_SYNC_TRY = 0.0
_LIB_TYPE = {}                         # lib_id -> CollectionType（媒体库分页按类型过滤用）
_SERIES_BG = {}                        # series_id -> {"ts":…, "url":…} 剧背景图（集的兜底）
_SERIES_BG_TTL = 600                   # 剧背景缓存秒数

_LANG = None                            # collector 注入的日志函数（可选）


def _log(msg):
    if callable(_LANG):
        _LANG("[emby] " + msg)


# ---------------------------------------------------------------- 配置 ----

def load_conf():
    try:
        with open(CONF_PATH, "r", encoding="utf-8") as f:
            c = json.load(f)
        if isinstance(c, dict) and c.get("server"):
            return c
    except (OSError, ValueError):
        pass
    return {}


def save_conf(conf):
    data_dir.ensure()
    tmp = CONF_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(conf, f, ensure_ascii=False, indent=1)
    os.replace(tmp, CONF_PATH)
    with _LOCK:
        _STATUS["ts"] = 0.0          # 配置变了，状态下次重查
        _HOME["data"] = None         # 换服务器旧缓存作废
        _DETAIL.clear()
    _log("配置已保存（%s）" % conf.get("server", "?"))


def conf_set(server, token, user_id, user=""):
    server = (server or "").strip().rstrip("/")
    if not server.startswith("http"):
        raise ValueError("服务器地址要以 http:// 或 https:// 开头")
    if not token or not user_id:
        raise ValueError("缺少 AccessToken / UserId")
    new = {"server": server, "token": token,
           "user_id": user_id, "user": user or ""}
    save_conf(new)


def login(server, username, password):
    """3.63：账号密码登录（/emby/Users/AuthenticateByName）—— 新装机没有
    凭据时，页面点 Emby 入口弹登录框，成功后凭据照 conf_set 落 emby.json。"""
    server = (server or "").strip().rstrip("/")
    if not server.startswith("http"):
        raise ValueError("服务器地址要以 http:// 或 https:// 开头")
    if not (username or "").strip():
        raise ValueError("请填写用户名")
    body = json.dumps({"Username": username.strip(),
                       "Pw": password or ""}).encode("utf-8")
    auth = ('MediaBrowser Client="elecmonitor", Device="elecmonitor-web", '
            'DeviceId="%s", Version="4.0"' % uuid.uuid4().hex[:12])
    req = urllib.request.Request(
        server + "/emby/Users/AuthenticateByName", data=body, method="POST",
        headers={"Content-Type": "application/json",
                 "X-Emby-Authorization": auth})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            d = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 401, 403):
            raise ValueError("用户名或密码不对")
        raise ValueError("服务器返回 %s" % exc.code)
    except OSError:
        raise ValueError("连不上服务器，请检查地址")
    user = d.get("User") or {}
    conf_set(server, d.get("AccessToken"), user.get("Id"),
             user.get("Name") or "")
    return {"ok": True, "user": user.get("Name") or ""}


# ---------------------------------------------------------------- HTTP ----

def _req(url, method="GET", timeout=10):
    conf = load_conf()
    req = urllib.request.Request(url, method=method,
                                 headers={"X-Emby-Token": conf.get("token", ""),
                                          "Accept": "application/json"})
    return urllib.request.urlopen(req, timeout=timeout)


def api(path, params=None, timeout=10):
    """带鉴权请求 Emby，返回 JSON。任何 HTTP 错误都抛出（调用方决定怎么降级）。"""
    conf = load_conf()
    base = conf.get("server", "")
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    with _req(url, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


# ---------------------------------------------------------------- 状态 ----

def status(fresh=False):
    """登录状态。成功结果缓存 60s；失败不缓存（下次马上重试）。"""
    now = time.time()
    with _LOCK:
        if not fresh and _STATUS["ts"] and now - _STATUS["ts"] < 60:
            s = dict(_STATUS)
            s.pop("ts", None)
            return s
    conf = load_conf()
    s = {"ok": False, "logged_in": False, "user": "",
         "server": conf.get("server", ""), "error": ""}
    if not conf.get("server") or not conf.get("token"):
        s["error"] = "未配置"
    else:
        try:
            me = api("/emby/Users/" + conf["user_id"], timeout=6)
            s.update({"ok": True, "logged_in": True,
                      "user": me.get("Name") or conf.get("user", "")})
        except Exception as exc:                      # noqa: BLE001
            s["error"] = repr(exc)[:150]
    with _LOCK:
        if s["logged_in"]:
            _STATUS.update({"ts": now, "ok": True, "logged_in": True,
                            "user": s["user"], "server": s["server"], "error": ""})
        else:
            _STATUS.update({"ts": 0.0, "ok": False, "logged_in": False,
                            "user": "", "server": s["server"], "error": s["error"]})
    return s


# ---------------------------------------------------------------- 图片 ----

def image(item_id, tag, itype="Primary", w=300):
    """透明代理图片字节（不落盘，缓存靠客户端 HTTP 缓存）。

    tag 进 URL → 用户在 Emby 端换海报后 tag 变、URL 变，客户端自动拉新图。
    本函数不做任何磁盘读写，也就没有任何清理负担。
    """
    if not item_id:
        raise ValueError("缺少 item id")
    itype = {"Primary": "Primary", "Backdrop": "Backdrop",
             "Thumb": "Thumb", "Logo": "Logo", "Banner": "Banner"}.get(itype, "Primary")
    try:
        w = max(64, min(int(w), 1920))
    except (TypeError, ValueError):
        w = 300
    conf = load_conf()
    q = {"maxWidth": w, "quality": 90, "api_key": conf.get("token", "")}
    if tag:
        q["tag"] = tag
    url = "%s/emby/Items/%s/Images/%s?%s" % (conf.get("server", ""), item_id, itype,
                                             urllib.parse.urlencode(q))
    with _req(url, timeout=15) as r:
        return r.read()


# ---------------------------------------------------------------- 同步 ----

def _img_url(item_id, tag, itype, w):
    return "/api/emby/img?item=%s&tag=%s&t=%s&w=%s" % (
        item_id, urllib.parse.quote(tag or ""), itype, w)


def _lean_list_item(x):
    """列表条目瘦身：前端要的字段 + 图片全部换成 /api/emby/img 本地地址。

    img_t（16:9 卡用）优先 Thumb，没有就用 Backdrop —— 2026-12-07 用户反馈
    继续观看部分条目黑框（只有海报没有 Thumb），回退链 Thumb→Backdrop→None；
    前端再回退到海报（object-fit:cover 自动裁剪，不会出黑边）。
    """
    it = x.get("ImageTags") or {}
    tag_p, tag_t = it.get("Primary", ""), it.get("Thumb", "")
    tag_b = (x.get("BackdropImageTags") or [""])[0]
    tag_l = it.get("Logo", "")
    ud = x.get("UserData") or {}
    # Emby 4.9 的 PlaybackPositionPercent 常回 0（实测 2026-12-07），只有 ticks
    # 是准的 —— 按 ticks/总时长现算百分比，续播按钮和进度条才有得显示
    pct = round(ud.get("PlaybackPositionPercent", 0) or 0)
    if not pct:
        tk = ud.get("PlaybackPositionTicks") or 0
        rt = x.get("RunTimeTicks") or 0
        if tk > 0 and rt > 0:
            pct = round(tk * 100.0 / rt)
    if tag_t:
        img_t = _img_url(x["Id"], tag_t, "Thumb", 460)
    elif tag_b:
        img_t = _img_url(x["Id"], tag_b, "Backdrop", 780)
    else:
        img_t = None
    return {
        "id": x.get("Id"), "name": x.get("Name", ""), "type": x.get("Type", ""),
        "year": x.get("ProductionYear"),
        "end_year": _end_year(x),
        "rating": x.get("CommunityRating"),
        "official": x.get("OfficialRating"),
        "runtime": x.get("RunTimeTicks"),
        "series": x.get("SeriesName", ""),
        # 3.48b：继续观看里的单集要能跳到所属剧的详情页（定位规则对所有入口生效）
        "series_id": x.get("SeriesId", ""),
        "season_id": x.get("SeasonId", ""),
        "container": (x.get("MediaSources") or [{}])[0].get("Container", "") if x.get("MediaSources") else "",
        "img_p": tag_p and _img_url(x["Id"], tag_p, "Primary", 300),
        "img_t": img_t,
        "img_b": tag_b and _img_url(x["Id"], tag_b, "Backdrop", 780),
        "img_l": tag_l and _img_url(x["Id"], tag_l, "Logo", 300),
        "played": bool(ud.get("Played")),
        "favorite": bool(ud.get("IsFavorite")),
        "unplayed": ud.get("UnplayedItemCount"),
        "pos": pct,
        "season": x.get("ParentIndexNumber"),
        "episode": x.get("IndexNumber"),
        "ep": ("S%d:E%d" % (x.get("ParentIndexNumber") or 0, x.get("IndexNumber") or 0))
              if x.get("Type") == "Episode" else "",
    }


def _dedupe(items):
    """同名词重（名称+年份）：Emby 库里同一部片的多版本/重复条目只留一个。"""
    seen, out = set(), []
    for x in items:
        k = ((x.get("Name") or "").strip().lower(), x.get("ProductionYear"))
        if k in seen:
            continue
        seen.add(k)
        out.append(x)
    return out


def _series_backdrop_url(series_id):
    """剧的背景图（集缺图时的兜底，同一部剧所有集共用），带 TTL 缓存。"""
    if not series_id:
        return ""
    with _LOCK:
        c = _SERIES_BG.get(series_id)
        if c and time.time() - c["ts"] < _SERIES_BG_TTL:
            return c["url"]
    url = ""
    try:
        d = api("/emby/Users/%s/Items/%s" % (load_conf()["user_id"], series_id),
                {"EnableImageTypes": "Backdrop"})
        tb = (d.get("BackdropImageTags") or [""])[0]
        if tb:
            url = _img_url(series_id, tb, "Backdrop", 780)
    except Exception:                                 # noqa: BLE001
        pass
    with _LOCK:
        _SERIES_BG[series_id] = {"ts": time.time(), "url": url}
    return url


def _end_year(x):
    e = x.get("EndDate") or ""
    if isinstance(e, str) and len(e) >= 4:
        return int(e[:4])
    return x.get("ProductionYearEnd")


_LIB_COLORS = {"movies": "#3b82f6", "tvshows": "#22c55e", "homevideos": "#0ea5e9",
               "music": "#f59e0b", "books": "#a78bfa", "boxsets": "#eab308"}


def _sync_once():
    conf = load_conf()
    uid = conf["user_id"]
    views = api("/emby/Users/%s/Views" % uid).get("Items", [])
    libs = []
    for v in views:
        ct = v.get("CollectionType") or ""
        if ct not in ("movies", "tvshows", "boxsets", "homevideos"):
            continue
        tag_t = (v.get("ImageTags") or {}).get("Thumb", "")
        tag_b = (v.get("BackdropImageTags") or [""])[0]
        tag_p = (v.get("ImageTags") or {}).get("Primary", "")
        cnt = api("/emby/Items/Counts", {"ParentId": v["Id"]}) if ct != "homevideos" else {}
        with _LOCK:
            _LIB_TYPE[v["Id"]] = ct       # 媒体库分页按类型过滤（tvshows 只出剧）
        libs.append({
            "id": v["Id"], "name": v.get("Name", ""), "type": ct,
            "count": (cnt.get("MovieCount") or cnt.get("SeriesCount") or cnt.get("Count")),
            "img_t": (tag_t or tag_b or tag_p) and _img_url(
                v["Id"], tag_t or tag_b or tag_p, "Thumb" if tag_t else ("Backdrop" if tag_b else "Primary"), 460),
            "color": _LIB_COLORS.get(ct, "#64748b"),
        })
    home = {"views": libs, "resume": [], "latest": {}}
    with _LOCK:
        _SYNC_STATE["progress"] = "首页行"
    r = api("/emby/Users/%s/Items/Resume" % uid,
            {"MediaTypes": "Video", "Limit": 12,
             "Fields": "ProductionYear,RunTime,SeriesName,MediaSources",
             "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"})
    for x in _dedupe(r.get("Items", [])):
        li = _lean_list_item(x)
        # 单集连 Thumb/Backdrop 都没有 → 用所属剧的背景图兜底（同一部剧所有集共用）
        if not li["img_t"] and x.get("Type") == "Episode" and x.get("SeriesId"):
            li["img_t"] = _series_backdrop_url(x["SeriesId"])
        home["resume"].append(li)
    for lib in libs:
        if lib["type"] == "homevideos":
            continue
        with _LOCK:
            _SYNC_STATE["progress"] = "最新" + lib["name"]
        params = {"ParentId": lib["id"], "SortBy": "DateCreated",
                  "SortOrder": "Descending", "Limit": 14, "Recursive": "true",
                  "Fields": "ProductionYear,RunTime,MediaSources",
                  "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"}
        # 2026-12-07：只出本级类型 —— 剧集库出剧（不出季/单集）、电影库只出电影，
        # 否则递归查询会把无元数据的裸条目（详情页显示文件名）和单集带出来。
        itype = {"movies": "Movie", "tvshows": "Series", "boxsets": "BoxSet"}.get(lib["type"])
        if itype:
            params["IncludeItemTypes"] = itype
        items = api("/emby/Users/%s/Items" % uid, params)
        home["latest"][lib["id"]] = [_lean_list_item(x) for x in _dedupe(items.get("Items", []))]
    with _LOCK:
        _HOME["ts"] = time.time()
        _HOME["data"] = home
    try:
        data_dir.ensure()
        tmp = HOME_CACHE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"ts": _HOME["ts"], "data": home}, f, ensure_ascii=False)
        os.replace(tmp, HOME_CACHE)
    except OSError:
        pass


def sync(force=False):
    """点开 Emby 入口时调：起后台线程连服务器全量刷首页。已有线程在跑就不重复。"""
    global _LAST_SYNC_TRY
    now = time.time()
    conf = load_conf()
    if not conf.get("server") or not conf.get("token"):
        return {"ok": False, "error": "未配置 Emby 服务器"}
    with _LOCK:
        if _SYNC_STATE["running"]:
            return {"ok": True, "running": True}
        if not force and now - _LAST_SYNC_TRY < SYNC_ONCE_S:
            return {"ok": True, "running": _SYNC_STATE["running"], "skipped": True}
        _LAST_SYNC_TRY = now
        _SYNC_STATE.update({"running": True, "last_err": "", "progress": "开始"})

    def _run():
        try:
            with _BUILD_LOCK:
                _sync_once()
            with _LOCK:
                _SYNC_STATE.update({"running": False, "last_ok": time.time()})
            _log("首页同步完成")
        except Exception as exc:                      # noqa: BLE001
            with _LOCK:
                _SYNC_STATE.update({"running": False, "last_err": repr(exc)[:200]})
            _log("首页同步失败: %r" % (exc,))

    threading.Thread(target=_run, name="emby-sync", daemon=True).start()
    return {"ok": True, "running": True}


def sync_state():
    with _LOCK:
        s = dict(_SYNC_STATE)
    with _LOCK:
        s["home_ts"] = _HOME["ts"]
        s["has_home"] = _HOME["data"] is not None
    if s["home_ts"] == 0:
        try:
            with open(HOME_CACHE, "r", encoding="utf-8") as f:
                d = json.load(f)
            s["home_ts"] = d.get("ts", 0)
            s["has_home"] = bool(d.get("data"))
        except (OSError, ValueError):
            pass
    return s


def home(fresh=False):
    """首页数据：先回内存，内存没有读盘（重启后窗口也能秒开）。都没有回 None。

    3.56：fresh=True（web 首页下拉刷新）→ 不管缓存直接现拉服务器重建 —— 原来
    下拉刷新只作废了前端快照，后端永远回同一份缓存，进度条怎么拉都不动。"""
    if fresh:
        try:
            with _BUILD_LOCK:
                _sync_once()
        except Exception as exc:                      # noqa: BLE001
            _log("首页现拉失败: %r" % (exc,))
    with _LOCK:
        if _HOME["data"] is not None:
            return {"ok": True, "ts": _HOME["ts"], "data": _HOME["data"]}
    try:
        with open(HOME_CACHE, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and d.get("data"):
            return {"ok": True, "ts": d.get("ts", 0), "data": d["data"]}
    except (OSError, ValueError):
        pass
    return {"ok": False, "error": "还没有同步过"}


def live():
    """3.56：轻量实时进度 —— 只拉「继续观看」+ 服务器正在播放会话。

    给 Emby 窗口定时刷新用（参照服务器控制台「正在播放」的实时位置）：每 20 秒
    一次、两次 API 调用，前端只原地更新进度条不整页重画。正在播的条目用会话里的
    PositionTicks 现算百分比（Resume 落库最长滞后 10 秒，会话位置是即时的）。"""
    conf = load_conf()
    uid = conf.get("user_id") or ""    # 4.10：取值要在未配置守卫之前（原来 KeyError）
    if not conf.get("server") or not uid:
        return {"ok": False, "error": "未配置 Emby 服务器"}
    try:
        r = api("/emby/Users/%s/Items/Resume" % uid,
                {"MediaTypes": "Video", "Limit": 12,
                 "Fields": "ProductionYear,RunTime,SeriesName,MediaSources",
                 "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"})
    except Exception as exc:                          # noqa: BLE001
        # 4.10：服务器重启 / token 失效时别往外抛（与下面 Sessions 的兜底同一口径）
        return {"ok": False, "error": repr(exc)[:150]}
    items = []
    for x in _dedupe(r.get("Items", [])):
        li = _lean_list_item(x)
        if not li["img_t"] and x.get("Type") == "Episode" and x.get("SeriesId"):
            li["img_t"] = _series_backdrop_url(x["SeriesId"])
        items.append(li)
    live_pos = {}
    try:
        for s in api("/emby/Sessions") or []:
            np = s.get("NowPlayingItem")
            if not np:
                continue
            if s.get("UserId") and s["UserId"] != uid:
                continue            # 别的账号在看的片，位置不该盖到我的进度上
            rt = np.get("RunTimeTicks") or 0
            pt = (s.get("PlayState") or {}).get("PositionTicks") or 0
            if rt > 0 and pt > 0:
                live_pos[str(np.get("Id"))] = round(min(100.0, pt * 100.0 / rt), 1)
    except Exception:                                 # noqa: BLE001
        pass
    for li in items:
        lp = live_pos.get(str(li["id"]))
        if lp is not None:
            li["pos"] = lp
    return {"ok": True, "resume": items}


def _kick_rebuild():
    """已看/收藏等变更后后台重建首页缓存（串行 + 5 秒节流，标记狂点不打爆）。"""
    global _REBUILD_LAST
    now = time.time()
    with _LOCK:
        if _SYNC_STATE["running"] or now - _REBUILD_LAST < 5:
            return
        _REBUILD_LAST = now

    def _r():
        try:
            with _BUILD_LOCK:
                _sync_once()
        except Exception:                             # noqa: BLE001
            pass
    threading.Thread(target=_r, name="emby-rebuild", daemon=True).start()


# ---------------------------------------------------------------- 列表/详情 ----

def _lib_type(lib_id):
    """库的 CollectionType（sync 时登记；没登记过就现查一次并缓存）。"""
    with _LOCK:
        t = _LIB_TYPE.get(lib_id)
    if t is not None:
        return t
    t = ""
    try:
        t = api("/emby/Users/%s/Items/%s" % (load_conf()["user_id"], lib_id),
                {}).get("CollectionType") or ""
    except Exception:                                 # noqa: BLE001
        pass
    with _LOCK:
        _LIB_TYPE[lib_id] = t
    return t


def lib_page(lib_id, start=0, limit=60, sort="SortName", order="Ascending",
             itypes="", search="", filt=""):
    """库内分页（真实数据，走服务器；图片地址换成本地缓存）。

    2026-12-07：剧集库只出剧（不出季/单集）、电影库只出电影 —— 由库的
    CollectionType 推导 IncludeItemTypes（调用方不传 itypes 时生效）；
    同名同年的重复条目只留一个。
    3.46：search=搜索词（SearchTerm）、filt=unplayed/played/favorite（Filters）。
    """
    conf = load_conf()
    if not itypes:
        itypes = {"tvshows": "Series", "movies": "Movie",
                  "boxsets": "BoxSet"}.get(_lib_type(lib_id), "")
    params = {"ParentId": lib_id, "StartIndex": max(0, int(start)),
              "Limit": max(1, min(int(limit), 120)),
              "SortBy": sort or "SortName", "SortOrder": order or "Ascending",
              "Recursive": "true", "Fields": "ProductionYear,RunTime,MediaSources",
              "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"}
    if itypes:
        params["IncludeItemTypes"] = itypes
    if search:
        params["SearchTerm"] = search
    f = {"unplayed": "IsUnplayed", "played": "IsPlayed",
         "favorite": "IsFavorite"}.get(filt or "")
    if f:
        params["Filters"] = f
    r = api("/emby/Users/%s/Items" % conf["user_id"], params, timeout=15)
    return {"ok": True, "total": r.get("TotalRecordCount", 0),
            "items": [_lean_list_item(x) for x in _dedupe(r.get("Items", []))]}


def _similar(item_id):
    conf = load_conf()
    try:
        # Emby 4.9：Similar 路由是 /Items/{id}/Similar?UserId=…（挂在 Users 下 404）
        r = api("/emby/Items/%s/Similar" % item_id,
                {"UserId": conf["user_id"], "Limit": 12,
                 "Fields": "ProductionYear,RunTime",
                 "EnableImageTypes": "Primary,Thumb,Backdrop"})
        return [_lean_list_item(x) for x in r.get("Items", [])]
    except Exception:                                 # noqa: BLE001
        return []


def item_detail(item_id, fresh=False):
    """电影/剧集/集详情。带 TTL 缓存；用户点「刷新元数据」时 fresh=True。"""
    with _LOCK:
        c = _DETAIL.get(item_id)
        if c and not fresh and time.time() - c["ts"] < DETAIL_TTL_S:
            return {"ok": True, "cached": True, "data": c["data"]}
    conf = load_conf()
    d = api("/emby/Users/%s/Items/%s" % (conf["user_id"], item_id),
            {"Fields": "Overview,People,Genres,Studios,Taglines,Path,MediaSources,"
                       "DateCreated,OfficialRating,CommunityRating,PremiereDate,"
                       "IndexNumber,ParentIndexNumber,SeriesName,RunTime",
             "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"})
    out = {"ok": True, "item": _lean_list_item(d),
           "overview": d.get("Overview") or "",
           "tagline": d.get("Taglines") or [],
           "genres": d.get("Genres") or [],
           "studios": [s.get("Name", "") for s in d.get("Studios") or []],
           "premiere": (d.get("PremiereDate") or "")[:10],
           "path": (d.get("MediaSources") or [{}])[0].get("Path", ""),
           "date_added": (d.get("DateCreated") or ""),
           "people": [{"name": p.get("Name", ""), "role": p.get("Role", ""),
                       "type": p.get("Type", ""),
                       "img": (p.get("PrimaryImageTag") and _img_url(
                           p.get("Id") or item_id, p["PrimaryImageTag"],
                           "Primary", 240)) or "",
                       "pid": p.get("Id") or ""}
                      for p in d.get("People") or []][:18],
           "media": _media_info(d)}
    if d.get("Type") in ("Movie", "Series", "Episode"):
        out["similar"] = _similar(item_id)
    if d.get("Type") == "BoxSet":
        # 3.47：系列详情要把该系列的所有电影列出来（用户 2026-12-07 反馈只显示封面
        # 没有内容 —— Emby 的 Similar 对 BoxSet 不给子片，得按 ParentId 现查）
        r = api("/emby/Users/%s/Items" % conf["user_id"],
                {"ParentId": item_id, "Recursive": "true", "Limit": 60,
                 "SortBy": "SortName", "SortOrder": "Ascending",
                 "Fields": "ProductionYear,RunTime,MediaSources",
                 "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"})
        out["children"] = [_lean_list_item(x) for x in _dedupe(r.get("Items", []))]
    if d.get("Type") == "Episode":
        out["series_id"] = d.get("SeriesId")
        # 集详情 hero 背景：自己没有 Backdrop/Thumb 时用剧的背景图兜底
        it = out["item"]
        if not it["img_b"] and not it["img_t"]:
            out["series_bg"] = _series_backdrop_url(d.get("SeriesId"))
    if d.get("Type") == "Series":
        # 3.46：下一集（服务器按观看记录算）—— 前端进剧详情直接定位到这个季/集
        nu = next_up(item_id)
        if nu.get("ok"):
            out["nextup"] = nu.get("item")
        # 3.48b：有播放记录（没看完）的那集 —— 定位规则的第一优先级
        #（用户 2026-12-07：胶囊显示有记录的季并定位到那集；NextUp 只是兜底）
        try:
            rr = api("/emby/Users/%s/Items/Resume" % conf["user_id"],
                     {"MediaTypes": "Video", "Limit": 1, "ParentId": item_id})
            ri = (rr.get("Items") or [{}])[0]
            if ri.get("Id"):
                out["resume_ep"] = {"id": ri.get("Id"), "season_id": ri.get("SeasonId", "")}
        except Exception:                                 # noqa: BLE001
            pass
    with _LOCK:
        _DETAIL[item_id] = {"ts": time.time(), "data": out}
        if len(_DETAIL) > 60:                        # 防长开窗口内存涨
            for k in sorted(_DETAIL, key=lambda k: _DETAIL[k]["ts"])[:-40]:
                _DETAIL.pop(k, None)
    return {"ok": True, "data": out}


def _media_info(d):
    """流信息原样透出（前端按 Emby App 的字段表渲染，空值行整行隐藏）。"""
    src = (d.get("MediaSources") or [{}])[0]
    streams = []
    for s in src.get("MediaStreams") or []:
        streams.append({k: s.get(k) for k in
                        ("Type", "Title", "DisplayTitle", "Language", "Codec",
                         "Profile", "Level", "DolbyVisionProfile", "DolbyVisionLevel",
                         "Width", "Height", "AspectRatio",
                         "IsInterlaced", "RealFrameRate", "AverageFrameRate",
                         "BitRate", "VideoRange", "ColorPrimaries", "ColorSpace",
                         "ColorTransfer", "BitDepth", "PixelFormat", "RefFrames",
                         "ChannelLayout", "Channels", "SampleRate", "IsDefault",
                         "IsForced", "IsHearingImpaired", "IsExternal")})
    size = src.get("Size")
    return {"container": (src.get("Container") or "").upper(),
            "size": size, "path": src.get("Path") or d.get("Path") or "",
            "added": src.get("DateCreated") or d.get("DateCreated") or "",
            "streams": streams}


def seasons(series_id):
    """季列表。3.50：右侧小字按原型稿规则现算（选季弹窗用）——
    「N 集 · 已看完」/「看到 Exx · xx%」/「N 集 · 未看完」/「N 集 · 未观看」。
    一次把全剧的集拉回来按季聚合，避免每季一发请求。"""
    conf = load_conf()
    r = api("/emby/Shows/%s/Seasons" % series_id,
            {"UserId": conf["user_id"], "Fields": "IndexNumber,Name"})
    items = [{"id": x["Id"], "name": x.get("Name", ""), "idx": x.get("IndexNumber")}
             for x in r.get("Items", [])]
    try:
        eps = api("/emby/Users/%s/Items" % conf["user_id"],
                  {"ParentId": series_id, "IncludeItemTypes": "Episode",
                   "Recursive": "true", "Limit": 500,
                   "Fields": "ParentIndexNumber,IndexNumber,RunTime"})
        agg = {}
        for e in eps.get("Items", []):
            ud = e.get("UserData") or {}
            tk = ud.get("PlaybackPositionTicks") or 0
            rt = e.get("RunTimeTicks") or 0
            pct = round(tk * 100.0 / rt) if (tk > 0 and rt > 0) else 0
            a = agg.setdefault(e.get("SeasonId") or e.get("ParentId"),
                               {"total": 0, "played": 0, "prog": None})
            a["total"] += 1
            if ud.get("Played"):
                a["played"] += 1
            elif pct > 0 and pct < 96 and a["prog"] is None:
                a["prog"] = {"ep": e.get("IndexNumber"), "pct": pct}
        for it in items:
            a = agg.get(it["id"])
            if not a or not a["total"]:
                continue
            if a["played"] >= a["total"]:
                it["stat"] = "%d 集 · 已看完" % a["total"]
            elif a["prog"]:
                it["stat"] = "看到 E%s · %d%%" % (a["prog"]["ep"] or "?",
                                                 min(a["prog"]["pct"], 99))
            elif a["played"] > 0:
                it["stat"] = "%d 集 · 未看完" % a["total"]
            else:
                it["stat"] = "%d 集 · 未观看" % a["total"]
    except Exception:                                     # noqa: BLE001
        pass
    return {"ok": True, "items": items}


def search(term, limit=40):
    """3.50：全局搜索（顶栏放大镜）—— 电影/剧/集 混排，按相关度回。"""
    term = (term or "").strip()
    if not term:
        return {"ok": True, "items": []}
    conf = load_conf()
    r = api("/emby/Users/%s/Items" % conf["user_id"],
            {"SearchTerm": term[:60], "Recursive": "true", "Limit": limit,
             "IncludeItemTypes": "Movie,Series,Episode",
             "Fields": "ProductionYear,RunTime,SeriesName",
             "EnableImageTypes": "Primary,Thumb,Backdrop,Logo"})
    return {"ok": True, "items": [_lean_list_item(x) for x in r.get("Items", [])]}


def episodes(series_id, season_id):
    conf = load_conf()
    r = api("/emby/Shows/%s/Episodes" % series_id,
            {"UserId": conf["user_id"], "SeasonId": season_id,
             "Fields": "Overview,PremiereDate,MediaSources,RunTime",
             "EnableImageTypes": "Primary,Thumb"})
    out = []
    sbg = None                       # 剧背景（懒加载：有集缺图才去取）
    for e in r.get("Items", []):
        it = _lean_list_item(e)
        it["overview"] = e.get("Overview") or ""
        it["premiere"] = (e.get("PremiereDate") or "")[:10]
        # 集缩略图兜底链：自己的 Thumb/Backdrop → 剧的 Backdrop（该剧所有集共用）
        if not it["img_p"]:
            if sbg is None:
                sbg = _series_backdrop_url(series_id)
            it["img_p"] = it["img_t"] or it["img_b"] or sbg
        out.append(it)
    return {"ok": True, "items": out}


# ---------------------------------------------------------------- 动作 ----

def play_target(item_id):
    """3.47：BoxSet（系列合辑）本身不是可播条目 —— 解析成里面第一部。

    优先未播放的第一部；全看完了就回第一部。其余类型原样返回。

    3.59：Series（剧）也不是可播条目 —— 解析成「该续播的那一集」
    （用户 2026-12-07：详情页有播放记录/进度时点播放 = 继续播放）：
      ① 继续观看里有这部剧的集（看到一半）→ 续播那集；
      ② 没有 → NextUp（下一未看集；全新剧 = 第一集，正好播未播放的集）；
      ③ 再没有（全看完）→ 第一集兜底（与 BoxSet 口径一致）。
    解析成 Episode 后，play_meta 与整季上下文/补队列复用现有链。
    """
    conf = load_conf()
    try:
        d = api("/emby/Users/%s/Items/%s" % (conf["user_id"], item_id),
                {"Fields": "Type"})
        if d.get("Type") == "Series":
            try:
                rr = api("/emby/Users/%s/Items/Resume" % conf["user_id"],
                         {"MediaTypes": "Video", "Limit": 1, "ParentId": item_id})
                ri = (rr.get("Items") or [{}])[0]
                if ri.get("Id"):
                    return ri["Id"]
            except Exception:                             # noqa: BLE001
                pass
            try:
                nu = next_up(item_id)
                if nu.get("ok") and (nu.get("item") or {}).get("id"):
                    return nu["item"]["id"]
            except Exception:                             # noqa: BLE001
                pass
            eps = api("/emby/Users/%s/Items" % conf["user_id"],
                      {"ParentId": item_id, "IncludeItemTypes": "Episode",
                       "Recursive": "true", "Limit": 1,
                       "SortBy": "ParentIndexNumber,IndexNumber",
                       "SortOrder": "Ascending", "Fields": "Type"})
            return (eps.get("Items") or [{}])[0].get("Id") or item_id
        if d.get("Type") != "BoxSet":
            return item_id
        items = api("/emby/Users/%s/Items" % conf["user_id"],
                    {"ParentId": item_id, "Recursive": "true", "Limit": 1,
                     "SortBy": "SortName", "SortOrder": "Ascending",
                     "Filters": "IsUnplayed", "Fields": "ProductionYear"}
                    ).get("Items", [])
        if not items:
            items = api("/emby/Users/%s/Items" % conf["user_id"],
                        {"ParentId": item_id, "Recursive": "true", "Limit": 1,
                         "SortBy": "SortName", "SortOrder": "Ascending"}
                        ).get("Items", [])
        return items[0]["Id"] if items else item_id
    except Exception:                                     # noqa: BLE001
        return item_id



# ------------------------------------------- Emby for Kodi Next Gen 推送（4.37）
# 4.37 新规则：本插件只负责把「要播哪一集/哪部片」推给盒子上已安装的
# Emby for Kodi Next Gen，由 Emby Next Gen 自己解析媒体并起播；本插件不再
# 拼 /emby/Videos/<id>/stream 直链，也不再把文件路径塞给 Kodi，因此 ISO 等
# 盒子能播的格式全部交给 Emby Next Gen 处理。进度也由 Emby Next Gen 自己
# 上报 Emby，本插件不再重复 Start/Progress/Stopped。
EMBY_GEN_ADDON_ID = "plugin.service.emby-next-gen"
EMBY_GEN_DEFAULT_PORT = 57342


def emby_gen_data_dir():
    """定位 Emby for Kodi Next Gen 的 addon_data 目录；找不到返回空串。"""
    env = (os.environ.get("ELEC_EMBY_GEN_DIR") or "").strip()
    if env:
        return env
    cands = []
    try:
        d = os.path.abspath(data_dir.DATA_DIR or "")
        # 常规：<userdata>/addon_data/service.elecmonitor → 同级 plugin.service.emby-next-gen
        if (os.path.basename(d) == "service.elecmonitor"
                and os.path.basename(os.path.dirname(d)) == "addon_data"):
            cands.append(os.path.join(os.path.dirname(d), EMBY_GEN_ADDON_ID))
    except Exception:                            # noqa: BLE001
        pass
    if os.name == "nt":
        appdata = os.environ.get("APPDATA") or ""
        if appdata:
            cands.append(os.path.join(appdata, "Kodi", "userdata", "addon_data",
                                      EMBY_GEN_ADDON_ID))
    else:
        cands.append("/storage/.kodi/userdata/addon_data/" + EMBY_GEN_ADDON_ID)
        cands.append(os.path.join(os.path.expanduser("~"), ".kodi", "userdata",
                                  "addon_data", EMBY_GEN_ADDON_ID))
    for c in cands:
        try:
            if c and os.path.isdir(c):
                return c
        except OSError:
            continue
    return ""


def emby_gen_servers():
    """读 Emby Next Gen 的 servers_*.json，返回已配置服务器列表（坏文件跳过）。"""
    d = emby_gen_data_dir()
    if not d:
        return []
    out = []
    seen = set()
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return []
    for name in names:
        if not (name.startswith("servers_") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        if p in seen:
            continue
        seen.add(p)
        try:
            with open(p, "r", encoding="utf-8") as f:
                x = json.load(f)
            if isinstance(x, dict):
                sid = str(x.get("ServerId") or "").strip()
                if sid:
                    x = dict(x, ServerId=sid)
                    out.append(x)
        except (OSError, ValueError):
            continue
    return out


def _norm_server_url(u):
    """归一化服务器地址：协议/主机小写、补齐默认端口、去掉尾部斜杠。"""
    s = str(u or "").strip().rstrip("/")
    if not s:
        return ""
    try:
        p = urllib.parse.urlsplit(s)
        scheme = (p.scheme or "").lower()
        host = (p.hostname or "").lower()
        if not scheme or not host:
            return s.lower()
        port = p.port or (443 if scheme == "https" else 80)
        path = (p.path or "").rstrip("/").lower()
        return "%s://%s:%d%s" % (scheme, host, port, path)
    except ValueError:
        return s.lower()


def emby_server_id(conf=None):
    """取当前 Emby 服务器的 System Id（用于匹配 Emby Next Gen 的 ServerId）。"""
    conf = conf if conf is not None else load_conf()
    if not conf or not conf.get("server"):
        return ""
    for path in ("/emby/System/Info", "/emby/System/Info/Public",
                 "/System/Info/Public"):
        try:
            d = api(path, {}, timeout=6)
            if isinstance(d, dict) and d.get("Id"):
                return str(d["Id"])
        except Exception:                    # noqa: BLE001
            continue
    return ""


def emby_gen_target(conf=None):
    """找到与当前登录 Emby 对应的 Emby Next Gen 服务器配置。"""
    conf = conf if conf is not None else load_conf()
    if not conf or not conf.get("server"):
        return {"ok": False, "error": "请先登录 Emby"}
    servers = emby_gen_servers()
    if not servers:
        return {"ok": False,
                "error": "未找到 Emby for Kodi Next Gen 配置，请确认盒子已安装并启用 Emby Next Gen"}
    sid = emby_server_id(conf)
    if sid:
        for s in servers:
            if str(s.get("ServerId") or "") == sid:
                return {"ok": True, "server_id": sid, "server": s}
    norm = _norm_server_url(conf.get("server"))
    if norm:
        for s in servers:
            for k in ("ServerUrl", "LocalAddress", "RemoteAddress"):
                if _norm_server_url(s.get(k)) == norm:
                    return {"ok": True,
                            "server_id": str(s.get("ServerId") or ""),
                            "server": s}
    return {"ok": False,
            "error": "Emby Next Gen 里没有配置这台 Emby 服务器，请先在 Emby Next Gen 中添加并同步"}


def emby_gen_kodi_map(server_id, emby_ids, kind="episode"):
    """EmbyId → Kodi 库 id（Emby Next Gen 数据库只读查询），供同季连播入队。"""
    sid = str(server_id or "").strip()
    ids = []
    for x in emby_ids or []:
        s = str(x or "").strip()
        if s.isdigit():
            ids.append(int(s))
    if not sid or not ids:
        return {}
    table = "Episode" if str(kind or "episode").lower() == "episode" else "Movie"
    d = emby_gen_data_dir()
    if not d:
        return {}
    try:
        userdata = os.path.dirname(os.path.dirname(os.path.abspath(d)))
        db = os.path.join(userdata, "Database", "emby_%s.db" % sid)
        if not os.path.isfile(db):
            return {}
        uri = "file:%s?mode=ro" % urllib.parse.quote(db.replace("\\", "/"),
                                                      safe="/:")
        con = sqlite3.connect(uri, uri=True, timeout=2.0)
        out = {}
        try:
            for i in range(0, len(ids), 400):
                chunk = ids[i:i + 400]
                q = ("SELECT EmbyId, KodiId FROM %s WHERE EmbyId IN (%s)"
                     % (table, ",".join("?" for _ in chunk)))
                for eid, kid in con.execute(q, chunk):
                    try:
                        kid = int(kid)
                    except (TypeError, ValueError):
                        continue
                    if kid:
                        out[str(eid)] = kid
        finally:
            con.close()
        return out
    except Exception:                            # noqa: BLE001
        return {}


def emby_gen_push(item_id, server_id="", host="127.0.0.1", port=None,
                  timeout=3.0):
    """把要播的条目推给本机 Emby Next Gen 事件端口（由盒子自己起播）。

    EVENT service;-1;?mode=play&item=<EmbyId>&server=<ServerId>
    注意查询串不能带前导 '/'（webservice 用 params[1:] 解析，'/?...' 会失配）。
    """
    iid = str(item_id or "").strip()
    if not iid:
        return {"ok": False, "error": "缺少媒体 id"}
    sid = str(server_id or "").strip()
    if not sid:
        t = emby_gen_target()
        if not t.get("ok"):
            return t
        sid = t.get("server_id") or ""
    if not sid:
        return {"ok": False, "error": "缺少 Emby Next Gen ServerId"}
    if port is None:
        try:
            port = int(os.environ.get("ELEC_EMBY_GEN_PORT") or
                       EMBY_GEN_DEFAULT_PORT)
        except (TypeError, ValueError):
            port = EMBY_GEN_DEFAULT_PORT
    msg = ("EVENT service;-1;?mode=play&item=%s&server=%s"
           % (urllib.parse.quote(iid), urllib.parse.quote(sid))).encode("utf-8")
    s = None
    try:
        s = socket.create_connection((host, int(port)), timeout=timeout)
        s.settimeout(timeout)
        s.sendall(msg)
        try:
            data = s.recv(512)
        except OSError:
            data = b""
    except OSError:
        return {"ok": False,
                "error": "Emby for Kodi Next Gen 服务未运行（%s:%s 连不上），请确认插件已启用"
                         % (host, port)}
    finally:
        try:
            if s is not None:
                s.close()
        except OSError:
            pass
    if b"200" not in (data or b""):
        return {"ok": False,
                "error": "Emby for Kodi Next Gen 未接受播放请求"}
    return {"ok": True, "server_id": sid, "item_id": iid, "mode": "emby_gen"}



def play_meta(item_id):
    """取 4.37 Emby Next Gen 推送需要的条目上下文（季/集/剧 id）。"""
    conf = load_conf()
    try:
        d = api("/emby/Users/%s/Items/%s" % (conf["user_id"], item_id), {})
        return {"ok": True,
                "type": d.get("Type") or "",
                "series_id": d.get("SeriesId") or "",
                "season_id": d.get("SeasonId") or "",
                "name": d.get("Name") or "",
                "series_name": d.get("SeriesName") or "",
                "season": d.get("ParentIndexNumber"),
                "episode": d.get("IndexNumber")}
    except Exception as exc:                          # noqa: BLE001
        return {"ok": False, "error": repr(exc)[:120]}

# 3.51：制作国家 → 首选音频语言。默认音轨/字幕按片的国家选（用户 2026-12-07 规则）。
# Emby 的 ProductionLocations 中英文都常见（「美国」/「United States of America」），两边都要配。
_COUNTRY_LANG = (
    ("中国", "zh"), ("大陆", "zh"), ("香港", "zh"), ("台湾", "zh"), ("澳门", "zh"),
    ("China", "zh"), ("Hong Kong", "zh"), ("Taiwan", "zh"), ("Macao", "zh"),
    ("日本", "ja"), ("Japan", "ja"),
    ("韩国", "ko"), ("南韩", "ko"), ("朝鲜", "ko"), ("Korea", "ko"),
    ("美国", "en"), ("USA", "en"), ("U.S.", "en"), ("United States", "en"),
    ("英国", "en"), ("UK", "en"), ("United Kingdom", "en"), ("Great Britain", "en"),
    ("加拿大", "en"), ("Canada", "en"), ("澳大利亚", "en"), ("Australia", "en"),
    ("新西兰", "en"), ("New Zealand", "en"), ("爱尔兰", "en"), ("Ireland", "en"),
    ("法国", "fr"), ("France", "fr"), ("德国", "de"), ("Germany", "de"),
    ("俄罗斯", "ru"), ("Russia", "ru"), ("意大利", "it"), ("Italy", "it"),
    ("西班牙", "es"), ("Spain", "es"), ("印度", "hi"), ("India", "hi"),
    ("泰国", "th"), ("Thailand", "th"),
)


def _script_lang(text):
    """3.51：按一段原文文字构成推断语言（OriginalTitle / 演员名用）。

    含假名→ja；含谚文→ko；汉字为主（且无假名）→zh；拉丁字母为主→en。
    注意：汉字→zh 只对「原文文字」可靠（OriginalTitle 是原文，演员名可能是
    汉化译名，所以演员名只取 ja/ko/en 三种强信号）。"""
    import re
    if not text:
        return ""
    text = str(text)
    if re.search(r"[\u3040-\u30ff]", text):
        return "ja"
    if re.search(r"[\uac00-\ud7af]", text):
        return "ko"
    n_han = len(re.findall(r"[\u4e00-\u9fff]", text))
    n_latin = len(re.findall(r"[A-Za-z]", text))
    if n_han and n_han >= n_latin:
        return "zh"
    if n_latin:
        return "en"
    return ""


def _cast_lang(people):
    """3.51：演员表译名推断片的语言（制作国家/原文片名都判不出时的兜底）。

    用户 2026-12-07 口径：汉化译名也看得出国籍 ——
    「汤姆·克鲁斯」带间隔号「·」= 西式译名 → en；「沈腾」「马伊琍」无点
    汉字名 = 中国演员 → zh。假名→ja、谚文→ko 仍是强信号。
    局限：日韩演员的汉字译名（新垣結衣/李秉宪）无点，会落在 zh 档；
    但日韩片通常已被制作国家/原文片名两道信号拦住，走不到这里。"""
    import re
    kana = hangul = dot = han = latin = 0
    cnt = 0
    for p in (people or [])[:12]:
        n = str((p or {}).get("Name") or "").strip()
        if not n:
            continue
        cnt += 1
        if re.search(r"[\u3040-\u30ff]", n):
            kana += 1
        elif re.search(r"[\uac00-\ud7af]", n):
            hangul += 1
        elif ("·" in n or "･" in n or "・" in n or "•" in n):
            dot += 1
        elif re.search(r"[\u4e00-\u9fff]", n):
            han += 1
        elif re.search(r"[A-Za-z]", n):
            latin += 1
    if not cnt:
        return ""
    if kana:
        return "ja"
    if hangul:
        return "ko"
    if dot * 2 > cnt:
        return "en"
    if han * 2 > cnt:
        return "zh"
    if latin * 2 >= cnt:
        return "en"
    return ""


def production_lang(item_id):
    """片的语言码（zh/ja/ko/en/…），信号按可靠度排序：
    ① 制作国家（用户规则本源）→ ② 原文片名 OriginalTitle（不受库汉化影响）
    → ③ 演员表名文强信号。都判不出返回 ""（选音效最好的兜底）。

    集要上溯到剧拿 ProductionLocations（单集自己一般没有）。"""
    conf = load_conf()
    ids = []
    people = []
    orig_titles = []
    try:
        d = api("/emby/Users/%s/Items/%s" % (conf["user_id"], item_id),
                {"Fields": "ProductionLocations,People"})
        if d.get("Type") == "Episode" and d.get("SeriesId"):
            ids.append(d["SeriesId"])
        people = d.get("People") or []
        if d.get("OriginalTitle"):
            orig_titles.append(d["OriginalTitle"])
    except Exception:                                 # noqa: BLE001
        pass
    ids.append(item_id)
    for iid in ids:
        try:
            d = api("/emby/Users/%s/Items/%s" % (conf["user_id"], iid),
                    {"Fields": "ProductionLocations,People"})
            if not people:
                people = d.get("People") or []
            if d.get("OriginalTitle"):
                orig_titles.append(d["OriginalTitle"])
        except Exception:                             # noqa: BLE001
            continue
        for loc in d.get("ProductionLocations") or []:
            name = str((loc or {}).get("Name") or "")
            for key, lang in _COUNTRY_LANG:
                if key in name:
                    return lang
    for t in orig_titles:
        lang = _script_lang(t)
        if lang:
            return lang
    return _cast_lang(people)



def next_up(series_id):
    """剧的「下一集」（服务器按观看记录算）：用它定位最后观看的季和集。"""
    conf = load_conf()
    try:
        r = api("/emby/Shows/NextUp",
                {"UserId": conf["user_id"], "SeriesId": series_id, "Limit": 1})
        items = r.get("Items") or []
        if not items:
            return {"ok": True, "item": None}
        x = items[0]
        return {"ok": True, "item": {"id": x.get("Id"), "season_id": x.get("SeasonId"),
                                     "season": x.get("ParentIndexNumber"),
                                     "ep": x.get("IndexNumber"),
                                     "name": x.get("Name", "")}}
    except Exception as exc:                          # noqa: BLE001
        return {"ok": False, "error": repr(exc)[:120], "item": None}


def set_played(item_id, played=True):
    conf = load_conf()
    path = "/emby/Users/%s/PlayedItems/%s" % (conf["user_id"], item_id)
    # 3.62 修复：_req 要完整 URL，这里漏拼 server 基址（按钮一直 502「unknown
    # url type」—— 用户「详情页所有按钮无法使用」的真因，3.48 起就带着）。
    with _req(conf["server"] + path, method=("POST" if played else "DELETE"),
              timeout=10):
        pass
    _kick_rebuild()                    # 3.56：已看状态变了，首页缓存不能还是旧的
    return {"ok": True, "played": bool(played)}


def set_favorite(item_id, fav=True):
    conf = load_conf()
    path = "/emby/Users/%s/FavoriteItems/%s" % (conf["user_id"], item_id)
    method = "POST" if fav else "DELETE"
    with _req(conf["server"] + path, method=method, timeout=10):   # 3.62：同上补基址
        pass
    _kick_rebuild()                    # 3.56：同上，收藏角标走的是首页缓存
    return {"ok": True, "favorite": bool(fav)}


def set_server(server, token, user_id, user=""):
    conf_set(server, token, user_id, user)
    return status(fresh=True)
