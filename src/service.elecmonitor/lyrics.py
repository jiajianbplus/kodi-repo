# -*- coding: utf-8 -*-
"""4.17 起：动态歌词 —— 按「文件名」搜歌词（绝不用 ID3/FLAC 内嵌名），返回带精确时间戳的 LRC 行。

歌词源：LRCLIB（开放曲库、精确原版）+ 网易云（快、中文冷门歌覆盖好）。
4.17 改为「两源并行择优」：两个源同时发请求，候选合并后按统一质量分排序取最优，
既拿到网易云的速度与覆盖，又保住 LRCLIB 的原版准确性（不会被翻唱/粤语版抢走）。

搜索严格只用「文件名」：调用方传进来的 title 来自 collector 的 song 分支——那里已经
把 ID3 标签标题换成了实际文件名（见 collector: itype=="song"）。本模块不再信任任何
内嵌 tag，只做文件名解析 + 匹配。

择优打分（_quality）权衡：歌名精确 > 歌手吻合 > 时长接近 > 有同步时间轴（核心，最高权重），
并对「翻唱/原唱/钢琴版/粤语版/DJ」等版本标记重罚，防止网易云的翻唱顶掉原版。
网易云先严格按「歌名匹配 + 时长差≤3s」筛选，超时的版本直接拒收。

缓存：data_dir/lyrics-cache/<hash>.json（含 lines），命中即返回，不重复联网。
读缓存时顺手剔除「作词/作曲」等元数据行，使旧缓存也能自愈。
"""
import concurrent.futures
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request

try:
    import data_dir
except Exception:                                  # pragma: no cover - 离线测试兜底
    data_dir = None

try:
    import t2s as _t2s                             # 繁→简字典（零依赖）
except Exception:                                  # pragma: no cover - 字典缺失时降级不转换
    _t2s = None

# 繁→简：有简体映射就转简体，没有则保留原字（即「简体优先，无简体则繁体」）。
# 词组最长匹配优先（如「乾坤」不误转为「干坤」），再逐字转换。
if _t2s is not None:
    _CHAR_MAP = dict(zip(_t2s.CHAR_SRC, _t2s.CHAR_DST))
    _PHRASE_MAP = {}
    for _p in _t2s.PHRASES_RAW.split("|"):
        if "=" in _p:
            _k, _v = _p.split("=", 1)
            # 保留「键值相同」的保护词组（如 乾坤=乾坤）：命中后原样输出，
            # 阻止单字表把「乾」误转成「干」。不能过滤掉它们。
            if _k:
                _PHRASE_MAP[_k] = _v
    _PHRASE_MAX = max((len(k) for k in _PHRASE_MAP), default=0)

    def to_simplified(text):
        if not text or not any(ord(c) > 127 for c in text):
            return text
        out = []
        i = 0
        n = len(text)
        while i < n:
            hit = None
            for L in range(min(_PHRASE_MAX, n - i), 1, -1):
                seg = text[i:i + L]
                if seg in _PHRASE_MAP:
                    hit = (seg, _PHRASE_MAP[seg])
                    break
            if hit:
                out.append(hit[1]); i += len(hit[0]); continue
            c = text[i]
            out.append(_CHAR_MAP.get(c, c))
            i += 1
        return "".join(out)
else:
    def to_simplified(text):                       # 字典缺失时原样返回，不影响主流程
        return text

GET_API = "https://lrclib.net/api/get"
SEARCH_API = "https://lrclib.net/api/search"
UA = "ElecMonitor/4.17 (lyrics; filename-based)"

# 网易云兜底源：LRCLIB 对部分中文歌（如「光荣」）只有纯文本、无时间轴时使用。
# 必须严格按「歌名 + 时长」筛选，避免选到 Remix / 翻唱版本造成歌词与音乐不同步。
NETEASE_SEARCH_API = "https://music.163.com/api/search/get"
NETEASE_LYRIC_API = "https://music.163.com/api/song/lyric"
NETEASE_UA = "Mozilla/5.0"
NETEASE_OK_DUR_DIFF = 3.0          # 时长允许误差（秒）；超过则判为不同版本，拒收

_LRC_TS = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_EXT_RE = re.compile(r"\.(flac|wav|ape|dsf|dff|mp3|m4a|aac|ogg|opus|wma|alac)$", re.I)
# 文件名里常见的无意义修饰，解析歌名时剥掉，提升命中
_JUNK = re.compile(r"[\(\[（【][^\)\]）】]*[\)\]）】]|\b(?:lossless|flac|wav|ape|dsd|dsf|hires|hi-res|无损|hq|remaster(?:ed)?)\b", re.I)

# 歌词元数据行（网易云常见「作词 : xxx」「作曲 : xxx」）：不入歌词正文。
# 中文去掉空白再匹配（兼容「作 词 : 文雅」），英文按原文匹配。
_META_CN = re.compile(
    r"^(?:作词|作詞|作曲|编曲|編曲|制作人|製作的?人?|监制|監製|演唱|原唱|"
    r"和声|和聲|录音|錄音|混音|母带|母帶|吉他|贝斯|貝斯|鼓手|弦乐|弦樂|词|曲)[:：]", re.I)
_META_EN = re.compile(
    r"^\s*(?:lyrics?|music|composed\s+by|written\s+by|produced\s+by|"
    r"arranged\s+by|mixed\s+by|recorded\s+by|lrc\s*by|made\s*by|edited\s*by)\s*[:：]", re.I)
# 版本标记：硬标记（基本可断定不是你要的那版）与软标记（Live/Remix，可能就是原版）
_COVER_HARD = re.compile(
    r"(?:cover|翻唱|原唱|伴奏|纯音乐|女声|男声|钢琴版|粤语版|dj版|加速版|减速版)", re.I)
_COVER_SOFT = re.compile(r"(?:live|remix|现场)", re.I)


def _log(msg):
    try:
        import sys
        sys.stderr.write("[lyrics] %s\n" % msg)
        sys.stderr.flush()
    except Exception:                                # noqa: BLE001
        pass


def parse_name(title):
    """从文件名解析 (track, artist)。只认文件名，不碰任何内嵌 tag。

      '周杰伦 - 晴天' -> ('晴天','周杰伦')；'周杰伦-青花瓷' -> ('青花瓷','周杰伦')
      '倒带 - 蔡依林' -> ('倒带','蔡依林')（歌名在前的情况由 fetch 交换重试兜底）
    返回 (track, artist)，artist 可能为空串。
    """
    if not title:
        return "", ""
    stem = _EXT_RE.sub("", str(title).strip()).strip()
    stem = _JUNK.sub("", stem).strip(" -_–—·")
    parts = [p.strip() for p in re.split(r"\s+[-–—_]\s+|\s*[-–—]\s*|\s*_\s*", stem) if p.strip()]
    if len(parts) >= 2:
        # 曲库多为「歌手 - 歌名」；第一段歌手、第二段歌名
        return parts[1], parts[0]
    return stem, ""


def _norm(s):
    return re.sub(r"\s+", "", (s or "")).lower()


def _is_meta(text):
    """是否歌词元数据行（作词/作曲/编曲/LRC by 等），这类行不该进歌词正文。"""
    raw = (text or "").strip()
    if not raw:
        return False
    if _META_CN.match(re.sub(r"\s+", "", raw)):
        return True
    return bool(_META_EN.match(raw))


def _cover_penalty(name):
    """版本标记罚分：翻唱/粤语版等硬标记重罚，Live/Remix 轻罚。"""
    p = 0.0
    if _COVER_HARD.search(name or ""):
        p -= 50
    if _COVER_SOFT.search(name or ""):
        p -= 15
    return p


def _cache_path(track, artist, duration):
    d = int(duration) if duration else 0
    key = hashlib.md5(("%s|%s|%d" % (_norm(track), _norm(artist), d)).encode("utf-8")).hexdigest()
    base = ""
    if data_dir is not None:
        try:
            base = data_dir.data("lyrics-cache")
        except Exception:                           # noqa: BLE001
            base = ""
    if not base:
        base = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lyrics-cache")
    try:
        os.makedirs(base, exist_ok=True)
    except OSError:
        return ""
    return os.path.join(base, key + ".json")


def _cache_get(track, artist, duration):
    p = _cache_path(track, artist, duration)
    if not p or not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except (OSError, ValueError):
        return None
    if isinstance(obj, dict) and obj.get("lines"):
        # 自愈：旧缓存里可能混着「作词/作曲」行，读的时候剔掉，不必重新联网
        kept = []
        for ln in obj["lines"]:
            if _is_meta(ln.get("text", "")):
                continue
            # 旧缓存可能是繁体歌词，读取时转简体（词组优先），无需重新联网
            if ln.get("text"):
                ln = dict(ln)
                ln["text"] = to_simplified(ln["text"])
            kept.append(ln)
        if len(kept) != len(obj["lines"]):
            _log("cache meta-lines stripped: %d -> %d" % (len(obj["lines"]), len(kept)))
        obj["lines"] = kept
    return obj


def _cache_put(track, artist, duration, obj):
    p = _cache_path(track, artist, duration)
    if not p:
        return
    tmp = p + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False)
        os.replace(tmp, p)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass


def parse_lrc(text):
    """LRC 文本 -> [{t, text}]，t 秒（浮点），按时间升序。支持一行多时间戳。
    自动过滤「作词/作曲」等元数据行。"""
    if not text:
        return []
    out = []
    for line in text.splitlines():
        stamps = list(_LRC_TS.finditer(line))
        if not stamps:
            continue
        content = _LRC_TS.sub("", line).strip()
        if not content or _is_meta(content):
            continue
        for m in stamps:
            mm, ss = int(m.group(1)), int(m.group(2))
            frac = m.group(3) or ""
            if len(frac) == 1:
                ms = int(frac) * 100
            elif len(frac) == 2:
                ms = int(frac) * 10
            elif len(frac) == 3:
                ms = int(frac)
            else:
                ms = 0
            out.append({"t": round(mm * 60 + ss + ms / 1000.0, 2),
                        "text": to_simplified(content)})
    out.sort(key=lambda x: x["t"])
    dedup = []
    for row in out:
        if dedup and abs(dedup[-1]["t"] - row["t"]) < 0.01 and dedup[-1]["text"] == row["text"]:
            continue
        dedup.append(row)
    return dedup


def _api_get(track, artist, duration=None):
    params = {"track_name": track}
    if artist:
        params["artist_name"] = artist
    if duration:
        params["duration"] = int(duration)
    req = urllib.request.Request(GET_API + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_search(track, artist, limit=8):
    params = {"track_name": track, "limit": limit}
    if artist:
        params["artist_name"] = artist
    req = urllib.request.Request(SEARCH_API + "?" + urllib.parse.urlencode(params),
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8"))


def _api_get_by_id(lyric_id):
    """按 LRCLIB 曲目的 id 取完整对象（含 syncedLyrics），用于手动点选后精确取词。"""
    req = urllib.request.Request(GET_API + "/" + urllib.parse.quote(str(lyric_id)),
                                 headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=12) as r:
        return json.loads(r.read().decode("utf-8"))


def _netease_search(kw, limit=12):
    """网易云歌曲搜索：返回 [{id,name,artist,duration_ms}]，只做元信息。"""
    params = {"s": kw, "type": 1, "limit": int(limit), "offset": 0}
    req = urllib.request.Request(
        NETEASE_SEARCH_API + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": NETEASE_UA, "Referer": "https://music.163.com"})
    with urllib.request.urlopen(req, timeout=12) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    songs = ((data.get("result") or {}).get("songs") or [])
    out = []
    for s in songs:
        arts = s.get("artists") or s.get("ar") or []
        artist = " / ".join(a.get("name", "") for a in arts if a.get("name"))
        out.append({
            "id": s.get("id"),
            "name": s.get("name") or "",
            "artist": artist,
            "duration_ms": s.get("duration") or 0,
        })
    return out


def _netease_lrc(lyric_id):
    """按歌曲 id 取网易云 LRC 文本（带 [mm:ss.xx] 时间轴）。"""
    params = {"id": lyric_id, "lv": 1, "kv": 1, "tv": -1}
    req = urllib.request.Request(
        NETEASE_LYRIC_API + "?" + urllib.parse.urlencode(params),
        headers={"User-Agent": NETEASE_UA, "Referer": "https://music.163.com"})
    with urllib.request.urlopen(req, timeout=12) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    return ((data.get("lrc") or {}).get("lyric") or "")


def _name_match(a, b):
    """歌名匹配：归一化后相等或互相包含（兼容「光荣 (cover)」「光辉岁月Live」等）。"""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return False
    return na == nb or na in nb or nb in na


def _has_lyrics(obj):
    return bool(obj.get("syncedLyrics") or obj.get("plainLyrics"))


def _norm_candidate(obj, matched, source):
    """把 LRCLIB 原始对象归一成统一候选（synced 与 plain 都保留，打分时区分）。"""
    syn = obj.get("syncedLyrics") or ""
    lines = parse_lrc(syn)
    plain = obj.get("plainLyrics") or ""
    if not lines and plain:
        lines = [{"t": -1, "text": to_simplified(ln.strip())} for ln in plain.splitlines()
                 if ln.strip() and not _is_meta(ln.strip())]
    return {
        "lines": lines,
        "synced": bool(syn and any(x["t"] >= 0 for x in lines)),
        "track": obj.get("trackName") or obj.get("name") or "",
        "artist": obj.get("artistName") or obj.get("artist") or "",
        "album": obj.get("albumName") or obj.get("album") or "",
        "duration": obj.get("duration") or 0,
        "source": source,
        "matched": matched,
    }


def _collect_lrclib(track, artist, duration, names):
    """LRCLIB 候选收集：精确 get（duration 微调）+ 模糊 search，含「歌名-歌手」交换顺序。

    所有请求并发发出（最多 6 路）——LRCLIB 单次往返 ~1.5s，串行试 5 个时长 + 2 次
    search 要 11s+，并发后冷加载降到 ~3s。候选全收，由统一打分择优。
    """
    orders = [(track, artist)]
    if artist:
        orders.append((artist, track))
    ds = ([int(duration), int(duration) - 1, int(duration) + 1,
           int(duration) - 2, int(duration) + 2] if duration else [0])

    def do_get(t, a, d):
        try:
            obj = _api_get(t, a, d if d else None)
            if _has_lyrics(obj):
                return [_norm_candidate(obj, "exact+dur" if d else "exact", "lrclib")]
        except urllib.error.HTTPError:
            pass
        except Exception as exc:                    # noqa: BLE001
            _log("get(%s,dur=%s): %r" % (t, d, exc))
        return []

    def do_search(t, a):
        out = []
        try:
            for c in _api_search(t, a):
                if _has_lyrics(c):
                    out.append(_norm_candidate(c, "search", "lrclib"))
        except Exception as exc:                    # noqa: BLE001
            _log("search(%s): %r" % (t, exc))
        return out

    jobs = []
    for t, a in orders:
        for d in ds:
            if d >= 0:
                jobs.append((do_get, (t, a, d)))
        jobs.append((do_search, (t, a)))

    cands = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            futs = [ex.submit(fn, *args) for fn, args in jobs]
            for fut in concurrent.futures.as_completed(futs):
                try:
                    cands.extend(fut.result() or [])
                except Exception as exc:            # noqa: BLE001
                    _log("lrclib job: %r" % (exc,))
    except Exception as exc:                        # noqa: BLE001 - 线程不可用时串行兜底
        _log("lrclib thread pool failed: %r" % (exc,))
        for fn, args in jobs:
            try:
                cands.extend(fn(*args) or [])
            except Exception as exc2:               # noqa: BLE001
                _log("lrclib serial job: %r" % (exc2,))
    return cands[:24]


def _collect_netease(track, artist, duration, names):
    """网易云候选收集：严格筛「歌名匹配 + 时长≤3s」，防翻唱/不同版本串台。"""
    if not track:
        return []
    kw = (artist + " " + track).strip() if artist else track
    songs = []
    try:
        songs = _netease_search(kw, 12)
    except Exception as exc:                        # noqa: BLE001
        _log("netease search(%s): %r" % (kw, exc))
    if not songs and artist:
        try:
            songs = _netease_search(track, 12)
        except Exception as exc:                    # noqa: BLE001
            _log("netease search(fallback): %r" % (exc,))
    if not songs:
        return []

    pool = []
    for s in songs:
        nm = s.get("name") or ""
        if not (_name_match(track, nm) or _norm(nm) in names):
            continue
        ms = float(s.get("duration_ms") or 0)
        dur_s = ms / 1000.0 if ms else 0
        if duration and dur_s and abs(dur_s - float(duration)) > NETEASE_OK_DUR_DIFF:
            continue                                # 时长差>3s：不同版本，拒收
        sc = 0.0
        if artist and _norm(artist) in _norm(s.get("artist")):
            sc += 50
        if duration and dur_s:
            sc += max(0, 20 - abs(dur_s - float(duration)) * 5)
        sc += _cover_penalty(nm)
        pool.append((sc, s, dur_s))
    if not pool:
        return []
    pool.sort(key=lambda x: x[0], reverse=True)

    cands = []
    for sc, s, dur_s in pool[:5]:                   # 最多取前 5 个候选的歌词
        try:
            lrc = _netease_lrc(s["id"])
        except Exception as exc:                    # noqa: BLE001
            _log("netease lrc(id=%s): %r" % (s.get("id"), exc))
            continue
        lines = parse_lrc(lrc)
        if not lines:
            continue
        cands.append({
            "lines": lines,
            "synced": any(x["t"] >= 0 for x in lines),
            "track": s.get("name") or track,
            "artist": s.get("artist") or artist,
            "album": "",
            "duration": dur_s or float(duration or 0),
            "source": "netease",
            "matched": "netease",
        })
    return cands


def _quality(c, track, artist, duration, names):
    """统一质量分（两源共用）：歌名精确 > 歌手吻合 > 时长接近 > 有同步时间轴。
    返回 <-9000 表示该候选歌名根本对不上，直接淘汰。"""
    cn, an = _norm(c.get("track")), _norm(track)
    if not cn:
        return -9999
    if cn == an:
        s = 100.0
    elif cn in names:                               # 「歌名-歌手」交换顺序的候选
        s = 78.0
    elif (an and an in cn) or (cn and cn in an):
        s = 55.0
    else:
        return -9999

    ca = _norm(c.get("artist"))
    if artist and ca:
        if ca == _norm(artist):
            s += 50
        elif any(ca == n or (n and n in ca) for n in names):
            s += 35
        else:
            s -= 25                                 # 歌手完全不符：多半是翻唱

    if duration and c.get("duration"):
        diff = abs(float(c["duration"]) - float(duration))
        if diff <= 1:
            s += 30
        elif diff <= 3:
            s += 14
        else:
            s -= 70                                 # 时长差太大：版本不同

    lines = c.get("lines") or []
    if c.get("synced") and any(x["t"] >= 0 for x in lines):
        s += 120                                    # 动态歌词核心：同步时间轴压倒性优先
    elif lines and all(x["t"] < 0 for x in lines):
        s -= 35                                     # 纯文本：能显示但不能滚动

    s += _cover_penalty(c.get("track") or "")
    if c.get("source") == "lrclib":
        s += 8                                      # 同分时 LRCLIB 原版更可靠，作微弱倾斜
    return s


def fetch(title, duration=0):
    """入口：title 就是文件名（已去扩展名或带扩展名都行）。duration 秒用于精确匹配。

    4.17：两源并行择优。返回 {ok, lines:[{t,text}], synced, track, artist, source,
    matched, ...}。缓存命中直接返回（读缓存时已剔除元数据行）。
    """
    track, artist = parse_name(title)
    if not track:
        return {"ok": False, "reason": "empty-track", "track": "", "artist": ""}

    hit = _cache_get(track, artist, duration)
    if hit is not None:
        # 自愈：旧版本（4.15 及以前）缓存的可能是一行 t=-1 的纯文本，看不到滚动。
        # 这种「无时间轴且非 final」的缓存要忽略，重新走两源择优。
        if hit.get("synced") or hit.get("final"):
            return dict(hit, cached=True)

    names = [x for x in [_norm(track), _norm(artist)] if x]

    # 两源并行：谁慢都不拖累谁（并行取 max 而非串行 sum），异常源不影响另一源。
    cands = []
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
            futures = [
                ex.submit(_collect_lrclib, track, artist, duration, names),
                ex.submit(_collect_netease, track, artist, duration, names),
            ]
            for fut in concurrent.futures.as_completed(futures):
                try:
                    cands.extend(fut.result() or [])
                except Exception as exc:            # noqa: BLE001
                    _log("source failed: %r" % (exc,))
    except Exception as exc:                        # noqa: BLE001 - 线程不可用时串行兜底
        _log("thread pool failed: %r" % (exc,))
        for fn in (_collect_lrclib, _collect_netease):
            try:
                cands.extend(fn(track, artist, duration, names) or [])
            except Exception as exc2:               # noqa: BLE001
                _log("serial source failed: %r" % (exc2,))

    scored = []
    for c in cands:
        q = _quality(c, track, artist, duration, names)
        if q > -9000:
            scored.append((q, c))
    if not scored:
        result = {"ok": False, "reason": "not-found", "track": track, "artist": artist,
                  "lines": [], "final": True}
        _cache_put(track, artist, duration, result)
        return result

    scored.sort(key=lambda x: x[0], reverse=True)
    best = scored[0][1]
    lines = best.get("lines") or []
    synced = bool(best.get("synced") and any(x["t"] >= 0 for x in lines))
    result = {
        "ok": bool(lines),
        "lines": lines,
        "synced": synced,
        "track": best.get("track") or track,
        "artist": best.get("artist") or artist,
        "album": best.get("album") or "",
        "duration": best.get("duration") or duration or 0,
        "source": best.get("source") or "",
        "matched": best.get("matched") or "",
        "final": not synced,                        # 纯文本无时间轴：已两源都试过，缓存不再重搜
    }
    _cache_put(track, artist, duration, result)
    return result


def search(kw, duration=0, limit=10):
    """手动搜索：按用户输入的关键词（歌名/「歌名 歌手」）返回候选列表。

    候选只带元信息 + 是否有同步歌词，不含歌词正文；用户点选后再走 pick() 取全文。
    duration 是当前歌曲时长：同步歌词优先，其次把时长最接近的版本排前面，
    帮用户最快找到与手上这首歌匹配的那条。两源同时给候选。
    """
    kw = (kw or "").strip()
    if not kw:
        return {"ok": False, "reason": "empty", "items": []}
    # 支持「歌名 歌手」：空格拆两段，分别给 track_name / artist_name，提升精度
    parts = re.split(r"\s+", kw, maxsplit=1)
    track = parts[0]
    artist = parts[1] if len(parts) > 1 else ""
    params = {"track_name": track, "limit": max(1, min(int(limit or 10), 20))}
    if artist:
        params["artist_name"] = artist
    items = []
    # 1) LRCLIB 候选
    try:
        req = urllib.request.Request(SEARCH_API + "?" + urllib.parse.urlencode(params),
                                     headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=12) as r:
            rows = json.loads(r.read().decode("utf-8"))
        for c in rows or []:
            syn = c.get("syncedLyrics") or ""
            plain = c.get("plainLyrics") or ""
            if not (syn or plain):
                continue
            items.append({
                "id": c.get("id"),
                "track": c.get("trackName") or "",
                "artist": c.get("artistName") or "",
                "album": c.get("albumName") or "",
                "duration": c.get("duration") or 0,
                "synced": bool(syn),
            })
    except Exception as exc:                        # noqa: BLE001
        _log("search lrclib(%s): %r" % (kw, exc))

    # 2) 网易云候选（id 用 "n" 前缀区分，pick 时走不同取词路径）
    # 只保留歌名匹配的；时长差做标记但不剔除（手动搜索交给用户判断），
    # 排在最前的是有同步歌词且时长最接近的。
    try:
        d0 = float(duration or 0)
    except (TypeError, ValueError):
        d0 = 0
    try:
        q = (artist + " " + track).strip() if artist else track
        for s in _netease_search(q, limit=max(8, int(limit or 10)))[:20]:
            if not _name_match(track, s.get("name")):
                continue
            ms = float(s.get("duration_ms") or 0)
            items.append({
                "id": "n" + str(s["id"]),
                "track": s.get("name") or "",
                "artist": s.get("artist") or "",
                "album": "",
                "duration": round(ms / 1000.0) if ms else 0,
                "synced": True,          # 网易云的 lrc 接口提供时间轴；pick 时再确认
            })
    except Exception as exc:                        # noqa: BLE001
        _log("search netease(%s): %r" % (kw, exc))

    # 有同步歌词的排前面；版本标记（翻唱/粤语版）、时长偏离的靠后，
    # 让最匹配的版本出现在最前面，减少用户翻找。
    items.sort(key=lambda x: (not x["synced"],
                              -_cover_penalty(x.get("track") or ""),
                              abs(float(x["duration"] or 0) - d0) if d0 else 0,
                              float(x["duration"] or 0)))
    return {"ok": bool(items), "items": items[:20]}


def pick(lyric_id, title, duration=0):
    """用户点选某条搜索结果后：按 id 取全文歌词，并覆写当前文件的缓存。

    覆写缓存是实现「记住用户选择」的关键——下次自动加载这首歌时 fetch() 直接
    命中缓存，用回用户选的版本，不会再自动搜到错误的那条。
    """
    str_id = str(lyric_id)
    is_netease = str_id.startswith("n")
    try:
        if is_netease:
            nid = str_id[1:]
            lrc = _netease_lrc(nid)
            lines = parse_lrc(lrc)                  # 已过滤「作词/作曲」元数据行
            result_seed = {"lines": lines, "synced": bool(lines and any(x["t"] >= 0 for x in lines)),
                           "track": "", "artist": "", "album": "", "duration": duration or 0,
                           "source": "netease-manual"}
        else:
            obj = _api_get_by_id(lyric_id)
            synced = obj.get("syncedLyrics") or ""
            lines = parse_lrc(synced)
            if not lines and obj.get("plainLyrics"):
                lines = [{"t": -1, "text": to_simplified(ln.strip())}
                         for ln in obj["plainLyrics"].splitlines()
                         if ln.strip() and not _is_meta(ln.strip())]
            result_seed = {"lines": lines, "synced": bool(synced and any(x["t"] >= 0 for x in lines)),
                           "track": obj.get("trackName") or "", "artist": obj.get("artistName") or "",
                           "album": obj.get("albumName") or "",
                           "duration": obj.get("duration") or duration or 0,
                           "source": "lrclib-manual"}
    except Exception as exc:                        # noqa: BLE001
        _log("pick(id=%s): %r" % (lyric_id, exc))
        return {"ok": False, "reason": "error", "lines": []}

    lines = result_seed["lines"]
    if not lines:
        return {"ok": False, "reason": "no-lyrics", "lines": []}

    result = {
        "ok": True,
        "lines": lines,
        "synced": result_seed["synced"],
        "track": result_seed["track"],
        "artist": result_seed["artist"],
        "album": result_seed["album"],
        "duration": result_seed["duration"],
        "source": result_seed["source"],
        "matched": "manual-pick",
        "final": True,                 # 用户手动确认的版本，缓存固定不再自动改
    }
    # 用「当前文件名」的 key 覆写缓存，让下次自动播放命中用户所选版本
    track, artist = parse_name(title or "")
    if track:
        _cache_put(track, artist, int(duration or 0), result)
    return result
