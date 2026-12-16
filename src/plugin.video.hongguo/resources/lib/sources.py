# SPDX-License-Identifier: GPL-3.0-only
"""Multi-station-source layer for the 真果鉴 (Zhenguojian) entry.

Ported from zhoufuweigg/guoapp native/core provider_*.go.  Each station is a
SourceProvider exposing categories / home / search / detail / stream.  The
existing Kodi UI, storage and the loopback MP4 bridge are reused; HLS sources
go through the loopback HLS proxy in proxy_runtime.

A source's ``stream`` returns a dict:
  {'url': str, 'referer': str, 'kind': 'hls' | 'mp4'}
"""
import contextlib
import gzip
import hashlib
import zlib
import hmac
import html
import json
import os
import re
import secrets
import threading
import time
import uuid
from html.parser import HTMLParser
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

# ``net`` installs the sinkhole-aware DNS resolver on import and its urlopen
# keeps the add-on's TLS behaviour, so station sources reach the real address
# even when a router ad-blocker black-holes the domain.
from . import dsd
from . import yeguo
from .net import urlopen
from .vendor_constants import VIDEO_UA


class SourceError(Exception):
    """A user-readable error for a station-source failure."""


def _str(value):
    return '' if value is None else str(value)


def clean_html(value):
    text = re.sub(r'<[^>]+>', ' ', _str(value))
    return ' '.join(html.unescape(text).replace('\u3000', ' ').split())


def fix_url(raw, base):
    raw = _str(raw).strip()
    if not raw:
        return ''
    if raw.startswith('//'):
        raw = 'https:' + raw
    elif raw.startswith('/'):
        raw = base + raw
    parsed = urlsplit(raw)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return ''
    return raw


def valid_http(value):
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    return parsed.scheme in ('http', 'https') and bool(parsed.hostname)


# Candidate patterns for the playable URL inside a MacCMS play page.  Stations
# differ in how they expose it: most assign it to ``var now``, but some only
# embed it in a JSON-ish ``url``/``src`` field or as a bare media link.  Trying
# every shape is what makes "部分内容无法播放" playable instead of raising
# "该集暂无可用播放地址".
_MEDIA_CANDIDATES = (
    re.compile(r'["\'](https?://[^"\'\s<>\\]+?\.m3u8(?:\?[^"\'\s<>\\]*)?)["\']', re.I),
    re.compile(r'["\'](https?://[^"\'\s<>\\]+?\.mp4(?:\?[^"\'\s<>\\]*)?)["\']', re.I),
    re.compile(r'\b(?:url|src|now|link)\s*[:=]\s*["\'](https?://[^"\'\s<>\\]+)["\']', re.I),
    re.compile(r'https?://[^"\'\s<>\\]+?\.(?:m3u8|mp4)(?:\?[^"\'\s<>\\]*)?', re.I),
)


def _normalize_url(value):
    value = html.unescape(_str(value).strip().strip('"').strip("'"))
    if value.startswith('//'):
        value = 'https:' + value
    return value


def extract_media(body, now_pattern=None):
    """Best-effort extraction of the playable URL from a play page.

    ``now_pattern`` (usually ``var now = "..."``) wins when present because it
    is the canonical MacCMS location.  Otherwise every other known shape is
    tried, filtering out the station's own HTML/PHP pages.
    """
    if now_pattern is not None:
        match = now_pattern.search(body)
        if match:
            value = _normalize_url(match.group(1))
            if valid_http(value):
                return value
    for pattern in _MEDIA_CANDIDATES:
        for match in pattern.finditer(body):
            raw = match.group(1) if pattern.groups else match.group(0)
            value = _normalize_url(raw)
            if not valid_http(value):
                continue
            path = urlsplit(value).path.lower()
            if path.endswith('.html') or path.endswith('.php') or path.endswith('/'):
                continue
            if path.endswith('.m3u8') or path.endswith('.mp4'):
                return value
    return ''


class _StreamCache(object):
    """Short-lived, in-process memoization of resolved episode stream URLs.

    Resolving an episode costs one extra HTTP request to the station's play
    page.  When the user plays episode after episode (or replays one) the same
    URL is needed again, so keeping it for a few minutes removes that round
    trip entirely and makes the next episode start instantly.
    """

    def __init__(self, ttl=900.0, limit=256):
        self._ttl = ttl
        self._limit = limit
        self._values = {}
        self._lock = threading.Lock()

    def get(self, key):
        with self._lock:
            entry = self._values.get(key)
            if entry is None:
                return None
            value, deadline = entry
            if deadline <= time.monotonic():
                self._values.pop(key, None)
                return None
            return dict(value)

    def put(self, key, value):
        with self._lock:
            if len(self._values) >= self._limit:
                oldest = min(self._values, key=lambda k: self._values[k][1])
                self._values.pop(oldest, None)
            self._values[key] = (dict(value), time.monotonic() + self._ttl)

    def clear(self):
        with self._lock:
            self._values.clear()


class _Response(object):
    """A decoded HTTP response, keeping every Set-Cookie header separately.

    CloudFront signed-cookie stations (剧果, 黄果) return three cookies
    (CloudFront-Policy / -Signature / -Key-Pair-Id) as *separate* Set-Cookie
    headers. Reading them through ``dict(headers.items())`` collapses the
    duplicates, which is exactly why an earlier port of 剧果 could never see a
    complete credential. The raw per-header list is preserved here.

    Note: 野果 does *not* use signed cookies -- it returns plain direct URLs.
    """

    __slots__ = ('body', 'status', 'headers', 'cookies')

    def __init__(self, body, status, headers, cookies):
        self.body = body
        self.status = status
        self.headers = headers
        self.cookies = cookies

    def text(self):
        return self.body.decode('utf-8', errors='replace')

    def json(self):
        try:
            return json.loads(self.body.decode('utf-8', 'replace'))
        except ValueError:
            raise SourceError('站源返回的数据格式无效') from None


def _decode_body(raw, encoding):
    encoding = (encoding or '').strip().lower()
    if encoding == 'gzip':
        return gzip.decompress(raw)
    if encoding == 'deflate':
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    return raw


class _Fetch:
    """Small HTTP helper shared by all station sources."""

    # A station's *first* request for a category can be far slower than the
    # rest: 青空 takes about 62 s to build its cache and about 1 s afterwards.
    # The ceiling therefore has to clear that cold path, otherwise the very
    # first visit to a category always fails and only a manual retry works.
    MAX_TIMEOUT = 90
    # The default UA, exposed so a provider can hand it to the media proxy when
    # the station requires the same client for playlists and segments.
    UA = VIDEO_UA

    def __init__(self, timeout=20, logger=None):
        self.timeout = max(5, min(self.MAX_TIMEOUT, int(timeout) if timeout else 20))
        self.logger = logger

    def log(self, message):
        if self.logger:
            try:
                self.logger(message)
            except Exception:
                pass

    def _send(self, method, url, headers=None, referer=None, cookie=None, body=None,
              timeout=None):
        merged = {'User-Agent': VIDEO_UA, 'Accept-Language': 'zh-CN,zh;q=0.9',
                  'Accept-Encoding': 'gzip, deflate, identity'}
        if referer:
            merged['Referer'] = referer
        if cookie:
            merged['Cookie'] = cookie
        if headers:
            merged.update(headers)
        request = Request(url, data=body, headers=merged, method=method)
        # A caller may ask for a longer wait than the default (a cold station
        # cache), but never for an unbounded one.
        wait = self.timeout if timeout is None else max(5, min(self.MAX_TIMEOUT, int(timeout)))
        try:
            with urlopen(request, timeout=wait) as response:
                raw = _decode_body(response.read(), response.headers.get('Content-Encoding'))
                return _Response(raw, response.status, dict(response.headers.items()),
                                 response.headers.get_all('Set-Cookie') or [])
        except HTTPError as error:
            raw = b''
            with contextlib.suppress(Exception):
                raw = _decode_body(error.read(), error.headers.get('Content-Encoding'))
            return _Response(raw, error.code, dict(error.headers.items()),
                             error.headers.get_all('Set-Cookie') or [])
        except URLError as error:
            raise SourceError('站源连接失败：{}'.format(error.reason)) from None
        except (OSError, ValueError) as error:
            raise SourceError('站源请求失败：{}'.format(error)) from None

    def get(self, url, headers=None, referer=None, timeout=None, cookie=None):
        return self._send('GET', url, headers=headers, referer=referer,
                          cookie=cookie, timeout=timeout)

    def post(self, url, body=b'', headers=None, referer=None, cookie=None, timeout=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        return self._send('POST', url, headers=headers, referer=referer,
                          cookie=cookie, body=body, timeout=timeout)

    def get_text(self, url, headers=None, referer=None, cookie=None, timeout=None):
        """GET and decode as text (HTML stations)."""
        return self.get(url, headers=headers, referer=referer, cookie=cookie,
                        timeout=timeout).text()

    def json(self, url, headers=None, referer=None, timeout=None, cookie=None):
        """GET a JSON document; JSON stations (青空) speak this and only this."""
        response = self.get(url, headers=headers, referer=referer,
                            timeout=timeout, cookie=cookie)
        if response.status >= 400:
            raise SourceError('站源返回 HTTP {}'.format(response.status))
        return response.json()

    def json_post(self, url, payload, headers=None, referer=None, cookie=None):
        """POST a JSON body and decode the JSON reply."""
        merged = dict(headers or {})
        merged.setdefault('Content-Type', 'application/json')
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        response = self.post(url, body=body, headers=merged, referer=referer, cookie=cookie)
        if response.status >= 400:
            raise SourceError('站源返回 HTTP {}'.format(response.status))
        return response.json()


def _card(id_, title, cover, badge='', tags='', description=''):
    return {'id': id_, 'title': title, 'cover': cover,
            'description': description, 'badge': badge, 'tags': tags}


class _HTMLCards(HTMLParser):
    """Generic helper base for HTML card parsing; subclasses set targets."""


class SourceProvider:
    id = ''
    name = ''
    _categories = []

    def categories(self):
        return list(self._categories)

    def home(self, page, category=''):
        raise NotImplementedError

    def search(self, keyword, page=1):
        raise NotImplementedError

    def detail(self, source_id):
        raise NotImplementedError

    def stream(self, episode):
        raise NotImplementedError


# ---------------------------------------------------------------------------
# 韩小圈 (hanxiaoquan) — MacCMS HTML site, HLS playback.
# Port of native/core/provider_hanxiaoquan.go
# ---------------------------------------------------------------------------

class Hanxiaoquan(SourceProvider):
    id = 'hanxiaoquan'
    name = '韩小圈'
    base = 'https://www.jennyhow.com'
    _categories = [
        {'id': '1', 'name': '最新韩剧'},
        {'id': '2', 'name': '韩国电影'},
        {'id': '3', 'name': '韩国综艺'},
        {'id': '4', 'name': '韩国动漫'},
    ]

    _CARD = re.compile(
        r'<a href="/hanxiaoquan/(\d+)\.html"[^>]*title="([^"]*)"[^>]*class="module-item-pic"')
    _IMG = re.compile(r'<img[^>]*data-src="([^"]+)"')
    _NOTE = re.compile(r'class="module-item-text"[^>]*>([^<]*)<')
    _CARD_TITLE = re.compile(r'<a href="/hanxiaoquan/\d+\.html"[^>]*class="module-item-title"[^>]*>([^<]*)</a>')
    _PAGE = re.compile(r'/hxq/([0-9]+)-(\d+)\.html')
    _TITLE = re.compile(r'<h1 class="page-title"[^>]*>(.*?)</h1>')
    _OG = re.compile(r'property="og:image"\s+content="([^"]+)"')
    _COVER = re.compile(r'<div class="video-cover">.*?<img[^>]*data-src="([^"]+)"')
    _INFO = re.compile(
        r'<span class="video-info-itemtitle">([^<]*)</span>\s*<div class="video-info-item[^"]*">(.*?)</div>')
    _AD = re.compile(r'@[^@]{1,60}@')
    _LINE_TAB = re.compile(r'href="#playlist(\d+)"[^>]*>\s*<i[^>]*></i>\s*([^<]+)')
    _EP = re.compile(r'<a title="([^"]*)" href="(/play/\d+-\d+-\d+\.html)"')
    _NOW = re.compile(r'var\s+now\s*=\s*["\']([^"\']+)["\']')
    _MEDIA = re.compile(r'https?://[^"\'\s<>\\]+\.(?:m3u8|mp4)(?:\?[^"\'\s<>\\]*)?', re.I)
    _NUM = re.compile(r'(\d+)')
    PAGE_SIZE = 24

    def __init__(self, fetch):
        self.fetch = fetch

    def _play_url(self, href):
        href = _str(href).strip()
        if not href:
            return ''
        if not href.startswith('http'):
            href = self.base + '/' + href.lstrip('/')
        parsed = urlsplit(href)
        host = (parsed.hostname or '').lower()
        if host not in ('jennyhow.com', 'www.jennyhow.com'):
            return ''
        if not parsed.path.lower().endswith('.html') or '/play/' not in parsed.path:
            return ''
        return href

    def _get(self, path, timeout=None):
        address = path if path.startswith('http') else self.base + path
        return self.fetch.get_text(address, referer=self.base + '/', timeout=timeout)

    def _stream_timeout(self):
        # A 线路 that hangs should fail fast so the backup 线路 (or the caller's
        # retry) can take over inside the resolve budget instead of stalling for
        # the full network timeout.
        return min(self.fetch.timeout, 6)

    def _clean(self, text):
        return clean_html(text)

    def _cards(self, body):
        items = []
        seen = set()
        for match in self._CARD.finditer(body):
            id_, title = match.group(1), self._clean(match.group(2))
            if not re.fullmatch(r'[0-9]{1,12}', id_) or id_ in seen:
                continue
            chunk = body[match.end():match.end() + 600]
            cover = ''
            img = self._IMG.search(chunk)
            if img:
                cover = fix_url(img.group(1), self.base)
            note = ''
            nm = self._NOTE.search(chunk)
            if nm:
                note = self._clean(nm.group(1))
            if not title:
                tm = self._CARD_TITLE.search(chunk)
                if tm:
                    title = self._clean(tm.group(1))
            if not title:
                continue
            seen.add(id_)
            items.append(_card(id_, title, cover, badge=note[:64]))
            if len(items) > 500:
                break
        return items

    def _page_count(self, body, category, page, count):
        max_page = page
        for m in self._PAGE.finditer(body):
            cat, num = m.group(1), int(m.group(2))
            if cat == category and num > max_page and num < 100000:
                max_page = num
        if max_page > page:
            return max_page
        return page + 1 if count >= self.PAGE_SIZE else page

    def home(self, page, category=''):
        page = max(1, min(100000, int(page) if page else 1))
        if category and not any(c['id'] == category for c in self._categories):
            raise SourceError('韩小圈内容分类无效')
        category = category or self._categories[0]['id']
        path = '/hxq/{}.html'.format(category)
        if page > 1:
            path = '/hxq/{}-{}.html'.format(category, page)
        body = self._get(path)
        items = self._cards(body)
        if not items:
            return {'items': [], 'has_more': False}
        last = self._page_count(body, category, page, len(items))
        return {'items': items, 'has_more': page < last}

    def search(self, keyword, page=1):
        keyword = _str(keyword).strip()
        if not keyword or len(keyword) > 256:
            raise SourceError('韩小圈搜索关键词无效')
        if page > 1:
            return {'items': [], 'has_more': False}
        body = self._get('/search.php?' + urlencode({'searchword': keyword}))
        return {'items': self._cards(body), 'has_more': False}

    def _info_fields(self, body):
        fields = {}
        for m in self._INFO.finditer(body):
            label = m.group(1).strip().rstrip('：').strip()
            value = self._clean(m.group(2))
            if label and value and label not in fields:
                fields[label] = value
        return fields

    def _pick_playlist(self, body):
        """Pick the playable 线路 (playlist tab) with the most episodes.

        Every 线路 is also scanned so that each episode keeps a list of *alternate*
        play URLs (from the other 线路).  When the primary 线路's stream is slow or
        dead, ``stream()`` falls back to these alternates -- this is the backup
        parse route that keeps 韩小圈 watchable even when one CDN/线路 is flaky.
        """
        line_names = {}
        for m in self._LINE_TAB.finditer(body):
            line_names[m.group(1)] = m.group(2).strip()
        line_ids = sorted(line_names)
        if not line_ids:
            line_ids = ['']
        best_name, best = '', []
        alternates = {}
        for line_id in line_ids:
            segment = body
            if line_id:
                marker = 'id="playlist' + line_id + '"'
                start = body.find(marker)
                if start < 0:
                    continue
                segment = body[start + len(marker):]
                end = segment.find('id="playlist')
                if end < 0:
                    end = segment.find('class="module-footer"')
                if end >= 0:
                    segment = segment[:end]
            chapters = []
            seen_path = set()
            line_urls = []
            for index, m in enumerate(self._EP.finditer(segment)):
                ep_title = self._clean(m.group(1))
                play_url = self._play_url(m.group(2))
                if not play_url or play_url in seen_path:
                    continue
                seen_path.add(play_url)
                order = index + 1
                num = self._NUM.search(ep_title)
                if num:
                    try:
                        parsed = int(num.group(1))
                        if 0 < parsed <= 100000:
                            order = parsed
                    except ValueError:
                        pass
                if not ep_title:
                    ep_title = '第 {} 集'.format(order)
                chapters.append({'id': play_url, 'number': order, 'title': ep_title,
                                 'referer': self.base + '/'})
                line_urls.append((order, play_url))
            if len(chapters) > len(best):
                best, best_name = chapters, line_names.get(line_id, '')
            for order, url in line_urls:
                bucket = alternates.setdefault(order, [])
                if url not in bucket:
                    bucket.append(url)
        if not best:
            raise SourceError('韩小圈暂无可播放分集')
        best.sort(key=lambda c: c['number'])
        return best_name, best, alternates

    def detail(self, source_id):
        if not re.fullmatch(r'[0-9]{1,12}', _str(source_id)):
            raise SourceError('韩小圈视频 ID 无效')
        body = self._get('/hanxiaoquan/{}.html'.format(source_id))
        name = ''
        tm = self._TITLE.search(body)
        if tm:
            name = self._clean(tm.group(1))
        if not name:
            raise SourceError('韩小圈详情缺少视频名称')
        cover = ''
        og = self._OG.search(body)
        if og:
            cover = fix_url(og.group(1), self.base)
        if not cover:
            cv = self._COVER.search(body)
            if cv:
                cover = fix_url(cv.group(1), self.base)
        fields = self._info_fields(body)
        description = fields.get('剧情') or fields.get('简介', '')
        description = self._AD.sub('', description)
        remark = fields.get('更新') or fields.get('状态', '')
        tags = []
        if fields.get('上映'):
            tags.append(fields['上映'] + '年')
        if fields.get('导演'):
            tags.append('导演 ' + fields['导演'][:32])
        if fields.get('主演'):
            tags.append('主演 ' + fields['主演'][:48])
        _, chapters, alternates = self._pick_playlist(body)
        for episode in chapters:
            alts = alternates.get(episode['number'], [])
            episode['play_urls'] = [url for url in alts if url != episode['id']]
        series = _card(source_id, name, cover, badge=remark[:64],
                       tags=' · '.join(tags[:5]), description=description[:12000])
        return {'series': series, 'episodes': chapters}

    def _resolve(self, play_url):
        if self._play_url(play_url) == '':
            raise SourceError('韩小圈播放页地址无效')
        body = self._get(play_url, timeout=self._stream_timeout())
        address = extract_media(body, self._NOW)
        if not address:
            raise SourceError('韩小圈该集暂无可用播放地址')
        if not valid_http(address):
            raise SourceError('韩小圈播放地址无效')
        kind = 'hls' if urlsplit(address).path.lower().endswith('.m3u8') else 'mp4'
        return {'url': address, 'referer': self.base + '/', 'kind': kind}

    def stream(self, episode):
        play_url = _str(episode.get('id') or episode.get('play_url'))
        if self._play_url(play_url) == '':
            raise SourceError('韩小圈播放页地址无效')
        # Primary 线路 first, then every known alternate from the other 线路.
        candidates = [play_url]
        for alt in episode.get('play_urls', []):
            if self._play_url(alt) and alt not in candidates:
                candidates.append(alt)
        for candidate in candidates:
            try:
                return self._resolve(candidate)
            except Exception:  # noqa: BLE001 - a failing 线路 just means try the next one
                continue
        raise SourceError('韩小圈该集暂无可用播放地址（已尝试 {} 条线路）'.format(len(candidates)))


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 鬼片 (guipian) — MacCMS HTML site; search falls back to RSS title matching.
# Port of native/core/provider_guipian.go
# ---------------------------------------------------------------------------

class Guipian(SourceProvider):
    id = 'guipian'
    name = '鬼片'
    base = 'https://guipianwu.com'
    _categories = [
        {'id': '3', 'name': '恐怖片'}, {'id': '6', 'name': '大陆鬼片'}, {'id': '7', 'name': '日韩鬼片'},
        {'id': '8', 'name': '林正英鬼片'}, {'id': '9', 'name': '港台鬼片'}, {'id': '10', 'name': '泰国鬼片'},
        {'id': '11', 'name': '欧美鬼片'}, {'id': '31', 'name': '剧情片'}, {'id': '12', 'name': '国产剧'},
        {'id': '13', 'name': '美剧'}, {'id': '14', 'name': '韩剧'}, {'id': '15', 'name': '日剧'},
        {'id': '16', 'name': '泰剧'}, {'id': '17', 'name': '港台剧'}, {'id': '18', 'name': '其他剧'},
        {'id': '23', 'name': '日韩动漫'}, {'id': '24', 'name': '国产动漫'}, {'id': '25', 'name': '欧美动漫'},
        {'id': '26', 'name': '港台动漫'},
    ]
    PAGE_SIZE = 24

    def __init__(self, fetch):
        self.fetch = fetch

    _MAIN_LIST = re.compile(r'<ul class="row video-list video-film-list[^"]*">(.*?)</ul>', re.S)
    _CARD = re.compile(r'<a class="video-link" href="/nv/(\d+)\.html"[^>]*title="([^"]*)"(.*?)</a>', re.S)
    _COVER = re.compile(r'data-(?:original|background)="([^"]+)"')
    _REMARK = re.compile(r'<div class="video-duration">(.*?)</div>')
    _PAGE_URL = re.compile(r'/list/([0-9]+)_(\d+)\.html')
    _TITLE = re.compile(r'<h1 class="media-title[^"]*">(.*?)</h1>')
    _TITLE_TAG = re.compile(r'<title>(.*?)</title>')
    _DETAIL_PIC = re.compile(r'<div class="detail-img"><img[^>]+src="([^"]+)"')
    _DETAIL_PIC2 = re.compile(r'<div class="detail-cover[^"]*"[^>]*data-original="([^"]+)"')
    _CONTENT = re.compile(r'简介：(.*?)</li>')
    _YEAR = re.compile(r'年份：<span>(.*?)</span>')
    _AREA = re.compile(r'地区：<span><a[^>]*>(.*?)</a>')
    _STATUS = re.compile(r'状态：(.*?)</span>')
    _ACTOR = re.compile(r'主演：(.*?)</span>')
    _ANCHOR = re.compile(r'<a[^>]*>([^<]+)</a>')
    _TAB = re.compile(r'<li class="swiper-slide ewave-tab[^"]*" data-target="#(ewave-playlist-\d+)">([^<]+)</li>')
    _EP = re.compile(r"<li><a title='([^']*)' href='([^']+)'")
    _NOW = re.compile(r'var\s+now\s*=\s*["\']([^"\']+)["\']')
    _MEDIA = re.compile(r'https?://[^"\'\s<>\\]+\.(?:m3u8|mp4)(?:\?[^"\'\s<>\\]*)?', re.I)
    _RSS_ITEM = re.compile(r'<item>(.*?)</item>', re.S)
    _RSS_TITLE = re.compile(r'<title>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</title>', re.S)
    _RSS_LINK = re.compile(r'/nv/(\d+)\.html')
    _NUM = re.compile(r'(\d+)')

    def _fetch(self, path, timeout=None):
        url = path if path.startswith('http') else self.base + path
        return self.fetch.get_text(url, referer=self.base + '/', timeout=timeout)

    def _stream_timeout(self):
        return min(self.fetch.timeout, 6)

    def _play_url(self, href):
        href = _str(href).strip()
        if not href:
            return ''
        if not href.startswith('http'):
            href = self.base + '/' + href.lstrip('/')
        parsed = urlsplit(href)
        if parsed.hostname not in ('guipianwu.com', 'www.guipianwu.com'):
            return ''
        if not parsed.path.endswith('.html') or '/play/' not in parsed.path:
            return ''
        return href

    def _valid_id(self, value):
        return value.isdigit() and 0 < int(value) <= 999999999999

    def _parse_cards(self, body):
        segment = body
        match = self._MAIN_LIST.search(body)
        if match:
            segment = match.group(1)
        items, seen = [], set()
        for m in self._CARD.finditer(segment):
            sid, title, chunk = m.group(1), clean_html(m.group(2)), m.group(3)
            if not self._valid_id(sid) or sid in seen or not title:
                continue
            seen.add(sid)
            cover = ''
            cm = self._COVER.search(chunk)
            if cm:
                cover = fix_url(cm.group(1), self.base)
            badge = ''
            bm = self._REMARK.search(chunk)
            if bm:
                badge = clean_html(bm.group(1))[:64]
            items.append(_card(sid, title[:512], cover, badge=badge))
            if len(items) > 500:
                break
        return items

    def categories(self):
        return list(self._categories)

    def home(self, page, category=''):
        page = max(1, int(page))
        if category:
            ok = any(c['id'] == category for c in self._categories)
            if not ok:
                raise SourceError('鬼片内容分类无效')
        else:
            category = self._categories[0]['id']
        path = '/list/{}.html'.format(category)
        if page > 1:
            path = '/list/{}_{}.html'.format(category, page)
        body = self._fetch(path)
        items = self._parse_cards(body)
        if not items:
            return {'items': [], 'has_more': False}
        max_page = page
        for m in re.finditer(r'/list/{0}_(\d+)\.html'.format(re.escape(category)), body):
            value = int(m.group(1))
            if value > max_page and value < 100000:
                max_page = value
        has_more = page < max_page if max_page > page else (len(items) >= self.PAGE_SIZE)
        return {'items': items, 'has_more': has_more}

    def _field(self, body, pattern):
        m = pattern.search(body)
        return clean_html(m.group(1)) if m else ''

    def _actors(self, body):
        m = self._ACTOR.search(body)
        if not m:
            return ''
        names = [clean_html(a.group(1)) for a in self._ANCHOR.finditer(m.group(1))]
        names = [n for n in names if n]
        return ' '.join(names) if names else clean_html(m.group(1))

    def detail(self, source_id):
        if not self._valid_id(source_id):
            raise SourceError('鬼片视频 ID 无效')
        body = self._fetch('/nv/{}.html'.format(source_id))
        title = self._field(body, self._TITLE)
        if not title:
            t = self._field(body, self._TITLE_TAG)
            if '提示信息' in t or '影片不存在' in t:
                raise SourceError('鬼片影片不存在')
            title = re.sub(r'《(.*?)》.*', r'\1', t).strip()
        if not title:
            raise SourceError('鬼片详情缺少视频名称')
        cover = fix_url((self._DETAIL_PIC.search(body) or self._DETAIL_PIC2.search(body)).group(1), self.base) \
            if (self._DETAIL_PIC.search(body) or self._DETAIL_PIC2.search(body)) else ''
        description = self._field(body, self._CONTENT)
        year, area, status = self._field(body, self._YEAR), self._field(body, self._AREA), self._field(body, self._STATUS)
        actors = self._actors(body)
        tags, seen = [], set()
        for value in ([year + '年'] if year else []) + ([area] if area else []) + \
                      ([actors] if actors else []):
            value = value.strip()
            if value and value not in seen and len(value) <= 48 and len(tags) < 16:
                seen.add(value)
                tags.append(value)
        episodes, alternates = self._pick_playlist(body, source_id)
        for episode in episodes:
            alts = alternates.get(episode['number'], [])
            episode['play_urls'] = [url for url in alts if url != episode['id']]
        return {'series': _card(source_id, title[:512], cover, badge=status[:64], tags=' '.join(tags),
                                description=description[:12000]),
                'episodes': episodes}

    def _pick_playlist(self, body, source_id):
        """Pick the 线路 with the most episodes, recording every 线路's play URL.

        Each episode also keeps the play URLs from the *other* 线路 so ``stream()``
        can fall back to a backup 线路 when the primary one is slow or dead.
        """
        tabs = self._TAB.findall(body)
        if not tabs:
            raise SourceError('鬼片未找到可用播放线路')
        best, seen = [], set()
        alternates = {}
        for anchor, name in tabs:
            if anchor in seen:
                continue
            seen.add(anchor)
            marker = 'id="{}"'.format(anchor)
            start = body.find(marker)
            if start < 0:
                continue
            segment = body[start + len(marker):]
            cut = segment.find('<div class="playlist-slide')
            if cut >= 0:
                segment = segment[:cut]
            else:
                cut = segment.find('</section>')
                if cut >= 0:
                    segment = segment[:cut]
            chapters, seen_path = [], set()
            line_urls = []
            for index, m in enumerate(self._EP.finditer(segment)):
                ep_title = clean_html(m.group(1))
                href = m.group(2).strip()
                play_url = self._play_url(href)
                if not play_url or play_url in seen_path:
                    continue
                seen_path.add(play_url)
                number = index + 1
                num = self._NUM.search(ep_title)
                if num:
                    value = int(num.group(1))
                    if 0 < value <= 100000:
                        number = value
                chapters.append({'id': play_url, 'number': number,
                                 'title': ep_title[:128] if ep_title else '第 {} 集'.format(number),
                                 'referer': self.base + '/'})
                line_urls.append((number, play_url))
            if len(chapters) > len(best):
                best = chapters
            for number, url in line_urls:
                bucket = alternates.setdefault(number, [])
                if url not in bucket:
                    bucket.append(url)
        if not best:
            raise SourceError('鬼片线路暂无可播放分集')
        best.sort(key=lambda e: e['number'])
        return best, alternates

    def search(self, keyword, page=1):
        keyword = keyword.strip()
        if not keyword:
            return {'items': [], 'has_more': False}
        body = self._fetch('/xml/rss.xml')
        needle = keyword.lower()
        matched, seen = [], set()
        for m in self._RSS_ITEM.finditer(body):
            seg = m.group(1)
            tm = self._RSS_TITLE.search(seg)
            im = self._RSS_LINK.search(seg)
            if not tm or not im:
                continue
            title = clean_html(tm.group(1))
            sid = im.group(1)
            if not title or not self._valid_id(sid) or sid in seen:
                continue
            if needle not in title.lower():
                continue
            seen.add(sid)
            matched.append(_card(sid, title[:512], ''))
        start = (page - 1) * self.PAGE_SIZE
        if start >= len(matched):
            return {'items': [], 'has_more': False}
        end = min(start + self.PAGE_SIZE, len(matched))
        return {'items': matched[start:end], 'has_more': end < len(matched)}

    def _resolve(self, play_url):
        if not self._play_url(play_url):
            raise SourceError('鬼片播放页地址无效')
        body = self._fetch(play_url, timeout=self._stream_timeout())
        address = extract_media(body, self._NOW)
        if not address:
            raise SourceError('鬼片该集暂无可用播放地址')
        if not valid_http(address):
            raise SourceError('鬼片播放地址无效')
        return {'url': address, 'referer': self.base + '/',
                'kind': 'hls' if urlsplit(address).path.lower().endswith('.m3u8') else 'mp4'}

    def stream(self, episode):
        play_url = _str(episode.get('id') or episode.get('page_url') or '')
        if not self._play_url(play_url):
            raise SourceError('鬼片播放页地址无效')
        # Primary 线路 first, then every alternate from the other 线路.
        candidates = [play_url]
        for alt in episode.get('play_urls', []):
            if self._play_url(alt) and alt not in candidates:
                candidates.append(alt)
        for candidate in candidates:
            try:
                return self._resolve(candidate)
            except Exception:  # noqa: BLE001 - a failing 线路 just means try the next one
                continue
        raise SourceError('鬼片该集暂无可用播放地址（已尝试 {} 条线路）'.format(len(candidates)))


# ---------------------------------------------------------------------------
# 黄豆 (huangdou) — signed AES-CBC + HMAC + gzip JSON API.
# Port of native/core/provider_huangdou.go
# ---------------------------------------------------------------------------

try:
    from Cryptodome.Cipher import AES as _AES
except ImportError:  # pragma: no cover
    try:
        from Crypto.Cipher import AES as _AES
    except ImportError:  # pragma: no cover
        # Bundled pure-Python AES (no external dependency required).
        from .aes_sw import AES as _AES


def _aes_cbc_encrypt(plain, key, iv):
    pad = 16 - len(plain) % 16
    plain = plain + bytes([pad]) * pad
    return _AES.new(key, _AES.MODE_CBC, iv).encrypt(plain)


def _aes_cbc_decrypt(blob, key, iv):
    out = _AES.new(key, _AES.MODE_CBC, iv).decrypt(blob)
    pad = out[-1]
    if not 1 <= pad <= 16:
        raise SourceError('黄豆解密结果异常')
    return out[:-pad]


class Huangdou(SourceProvider):
    id = 'huangdou'
    name = '黄豆'
    base = 'https://tideember.cc'
    alt = 'https://xqjurgek.top'
    _version = '2.0.0'
    _platform_key = b'7961beb44246e3012ce228d6b5ced05a'
    _UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/120 Safari/537.36')
    _categories = [{'id': 'all', 'name': '全部'}]
    PAGE_SIZE = 30

    def __init__(self, fetch):
        self.fetch = fetch
        self.device_id = secrets.token_hex(16)
        self.session_id = self.device_id
        self.host = self.base

    def _call(self, path, data):
        # requestId must be a canonical 36-char UUID: the gateway hashes it with
        # the platform key to derive the body key, so a non-UUID shape produces a
        # key the server cannot reproduce.
        rid = '{}-{}-{}-{}-{}'.format(secrets.token_hex(4), secrets.token_hex(2),
                                      secrets.token_hex(2), secrets.token_hex(2),
                                      secrets.token_hex(6))
        key = hmac.new(self._platform_key, bytes.fromhex(rid.replace('-', '')), hashlib.sha256).digest()
        iv = os.urandom(16)
        plain = json.dumps({'token': '', 'deviceId': self.device_id, 'data': data},
                           ensure_ascii=False, separators=(',', ':')).encode()
        gz = gzip.compress(plain)
        body = iv + _aes_cbc_encrypt(gz, key, iv)
        timestamp = str(int(time.time()))
        sign_raw = 'Dart|{}|{}|{}|{}'.format(self.session_id, rid, timestamp, path)
        sign = hashlib.sha256(sign_raw.encode()).hexdigest() + '-' + timestamp
        url = self.host.rstrip('/') + '/api' + path
        headers = {'User-Agent': self._UA, 'Accept': '*/*', 'Origin': self.host,
                   'Referer': self.host + '/home', 'Content-Type': 'application/octet-stream',
                   'version': self._version, 'deviceType': 'web', 'requestId': rid,
                   'sessionId': self.session_id, 'time': timestamp, 'sign': sign}
        request = Request(url, data=body, headers=headers)
        with urlopen(request, timeout=self.fetch.timeout) as response:
            blob = response.read()
        return self._decode(blob, key)

    def _decode(self, blob, key):
        if json and not blob.lstrip().startswith(b'{') and not blob.lstrip().startswith(b'['):
            pass
        try:
            return json.loads(blob.decode('utf-8', 'replace'))
        except Exception:
            pass
        if len(blob) < 32:
            raise SourceError('黄豆响应过短')
        plain = _aes_cbc_decrypt(blob[16:], key, blob[:16])
        if plain[:2] == b'\x1f\x8b':
            plain = gzip.decompress(plain)
        try:
            return json.loads(plain.decode('utf-8', 'replace'))
        except Exception as exc:
            raise SourceError('黄豆响应格式异常') from exc

    @staticmethod
    def _data_map(value):
        if isinstance(value, dict):
            data = value.get('data')
            if isinstance(data, dict):
                return data
            return value
        return {}

    @staticmethod
    def _list(value):
        if isinstance(value, dict):
            for key in ('list', 'items', 'data'):
                sub = value.get(key)
                if isinstance(sub, list):
                    return sub
        return value if isinstance(value, list) else []

    @staticmethod
    def _first(data, *keys):
        for key in keys:
            value = data.get(key)
            if isinstance(value, (str, int, float)) and value not in (None, ''):
                return str(value)
        return ''

    def _card_from(self, item):
        if not isinstance(item, dict):
            return None
        sid = self._first(item, 'id', 'drama_id').removeprefix('rp_')
        if not sid:
            return None
        title = self._first(item, 'name', 'title', 't') or sid
        cover = self._first(item, 'img_y', 'img_x', 'img', 'cover', 'pic')
        remark = self._first(item, 'update_label', 'corner')
        if not remark:
            count = self._first(item, 'episode_count')
            if count:
                remark = '全' + count + '集'
        tags = item.get('tags') if isinstance(item.get('tags'), list) else []
        return _card(sid, title[:512], cover, badge=remark[:64],
                     tags=' '.join(str(t) for t in tags)[:200],
                     description=(self._first(item, 'description', 'summary') or '')[:4000])

    def categories(self):
        return list(self._categories)

    def home(self, page, category=''):
        page = max(1, int(page))
        try:
            decoded = self._call('/drama/list', {'page': str(page), 'page_size': str(self.PAGE_SIZE)})
        except Exception:
            if self.host == self.base:
                self.host = self.alt
                decoded = self._call('/drama/list', {'page': str(page), 'page_size': str(self.PAGE_SIZE)})
            else:
                raise
        rows = [r for r in self._list(decoded) if isinstance(r, dict)]
        items = [c for c in (self._card_from(r) for r in rows) if c]
        return {'items': items, 'has_more': len(rows) >= self.PAGE_SIZE}

    def search(self, keyword, page=1):
        page = max(1, int(page))
        keyword = keyword.strip()
        if not keyword:
            return {'items': [], 'has_more': False}
        try:
            decoded = self._call('/drama/list', {'keywords': keyword, 'page': str(page), 'page_size': str(self.PAGE_SIZE)})
        except Exception:
            if self.host == self.base:
                self.host = self.alt
                decoded = self._call('/drama/list', {'keywords': keyword, 'page': str(page), 'page_size': str(self.PAGE_SIZE)})
            else:
                raise
        rows = [r for r in self._list(decoded) if isinstance(r, dict)]
        items = [c for c in (self._card_from(r) for r in rows) if c]
        return {'items': items, 'has_more': len(rows) >= self.PAGE_SIZE}

    def detail(self, source_id):
        source_id = source_id.removeprefix('rp_')
        decoded = self._call('/drama/detail', {'id': source_id})
        row = self._data_map(decoded)
        title = self._first(row, 'name', 'title', 't') or source_id
        cover = self._first(row, 'img_y', 'img_x', 'img', 'cover', 'pic')
        description = self._first(row, 'description', 'summary')
        tags = row.get('tags') if isinstance(row.get('tags'), list) else []
        episodes_raw = self._list(row.get('episodes'))
        episodes = []
        if episodes_raw:
            for i, ep in enumerate(episodes_raw):
                if not isinstance(ep, dict):
                    continue
                seq = int(self._first(ep, 'seq', 'episode', 'ep') or i + 1)
                if seq <= 0:
                    seq = i + 1
                title_text = self._first(ep, 'name', 'title') or '第{}集'.format(seq)
                episodes.append({'id': seq, 'number': seq, 'title': title_text[:128], 'sid': source_id})
        else:
            count = int(self._first(row, 'episode_count', 'free_episodes') or 0)
            if count <= 0:
                count = 0
            episodes = [{'id': i + 1, 'number': i + 1, 'title': '第{}集'.format(i + 1), 'sid': source_id}
                        for i in range(min(count, 5000))]
        episodes.sort(key=lambda e: e['number'])
        return {'series': _card(source_id, title[:512], cover, badge='',
                                tags=' '.join(str(t) for t in tags)[:200], description=description[:4000]),
                'episodes': episodes}

    def stream(self, episode):
        source_id = str(episode.get('sid') or '').removeprefix('rp_')
        seq = int(episode.get('id') or 0)
        if not source_id or seq <= 0:
            raise SourceError('黄豆分集信息无效')
        decoded = self._call('/drama/play', {'id': source_id, 'seq': str(seq)})
        data = self._data_map(decoded)
        media = self._first(data, 'm3u8', 'url', 'play_url', 'playUrl')
        if not media:
            media = '{}/api/drama/hls/{}/{}/play.m3u8?line=free'.format(
                self.host, quote(source_id), seq)
        if media.startswith('//'):
            media = 'https:' + media
        elif not valid_http(media):
            media = self.host + '/' + media.lstrip('/')
        if not valid_http(media):
            raise SourceError('黄豆播放地址无效')
        return {'url': media, 'referer': self.host + '/home',
                'kind': 'hls' if urlsplit(media).path.lower().endswith('.m3u8') else 'mp4'}


# ---------------------------------------------------------------------------
# 青空 (sorani) — plain JSON API; anime / theatrical / tokusatsu.
# Port of native/core/provider_sorani.go + provider_sorani_client.go
# ---------------------------------------------------------------------------

class Sorani(SourceProvider):
    id = 'sorani'
    name = '青空'
    site = 'https://www.sorani.net'
    api = 'https://api.sorani.cc/sorani-cms/api'
    # 青空 answers 401 unless both headers are present and point at the site.
    _UA = ('Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36')
    _categories = [
        {'id': '1', 'name': 'TV番剧'},
        {'id': '2', 'name': '剧场动画'},
        {'id': '5', 'name': '特摄剧场'},
    ]
    # Only this line code is known to return a playable URL upstream; any other
    # value answers with an empty playUrl.
    _LINE = 'anime_jp_m3u8'
    # 青空 answers in ~1 s once its own cache is warm, but ~62 s on the first
    # request for a category. Give that cold path room to finish.
    _COLD_TIMEOUT = 90
    PAGE_SIZE = 24

    def __init__(self, fetch):
        self.fetch = fetch

    # -- transport --------------------------------------------------------
    def _headers(self):
        return {'User-Agent': self._UA, 'Accept': 'application/json, text/plain, */*'}

    def _request(self, route, params=None):
        url = self.api + route
        if params:
            url += '?' + urlencode(params)
        # Referer is what the API actually checks; without it a perfectly valid
        # route still answers 401.
        headers = dict(self._headers())
        headers['Origin'] = self.site
        # 青空 builds its per-category cache on the first request, which takes
        # about a minute (measured on the box: 62 s cold, 1 s warm).  The
        # listing is produced on a background thread, so it can afford to wait
        # for that first answer instead of failing and looking "empty".
        value = self.fetch.json(url, headers=headers, referer=self.site + '/',
                                timeout=self._COLD_TIMEOUT)
        if isinstance(value, dict):
            code = value.get('code')
            if code not in (None, '', 200, '200'):
                raise SourceError('青空接口错误：' + _str(value.get('message') or value.get('msg') or code)[:120])
        return value

    @staticmethod
    def _payload(value):
        """Unwrap {code,data:{...}} / {code,data:[...]} / bare payload."""
        if isinstance(value, dict) and 'data' in value:
            return value['data']
        return value

    @staticmethod
    def _rows(payload):
        """Records live under records / list / items / rows, or are the array."""
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ('records', 'list', 'items', 'rows'):
                rows = payload.get(key)
                if isinstance(rows, list):
                    return rows
        return None

    @staticmethod
    def _numeric(value):
        value = _str(value).strip()
        return bool(value) and len(value) <= 64 and value.isdigit() and int(value) > 0

    # -- mapping ----------------------------------------------------------
    @staticmethod
    def _text(row, *keys):
        for key in keys:
            value = row.get(key)
            if isinstance(value, (str, int, float)) and _str(value).strip():
                return _str(value).strip()
        return ''

    @classmethod
    def _cover(cls, value):
        return fix_url(_str(value or ''), cls.site)

    @classmethod
    def _card_from(cls, row):
        if not isinstance(row, dict):
            return None
        identifier = cls._text(row, 'id', 'videoId')
        title = cls._text(row, 'title', 'name', 'videoTitle')
        if not cls._numeric(identifier) or not title:
            return None
        description = cls._text(row, 'summary', 'description', 'intro', 'desc')
        cover = cls._cover(next((row[key] for key in
                                 ('cover', 'coverLarge', 'coverSmall', 'coverThumb', 'backgroundImage')
                                 if _str(row.get(key)).strip()), ''))
        tags = []
        for value in (cls._text(row, 'categoryName'), cls._text(row, 'area'),
                      cls._text(row, 'year', 'publishDate')):
            if value and value not in tags and len(tags) < 8:
                tags.append(value[:48])
        count = 0
        for key in ('episodeCount', 'totalEpisode', 'episodes', 'total'):
            raw = _str(row.get(key)).strip()
            if raw.isdigit():
                try:
                    count = max(count, min(int(raw), 100000))
                except ValueError:
                    pass
        badge = '全{}集'.format(count) if count > 0 else cls._text(row, 'categoryName')
        return _card(identifier, title[:512], cover, badge=badge[:64],
                     tags=' · '.join(tags), description=description[:12000])

    # -- provider API -----------------------------------------------------
    def home(self, page, category=''):
        page = max(1, min(100000, int(page) if page else 1))
        if category and not any(c['id'] == category for c in self._categories):
            raise SourceError('青空内容分类无效')
        params = {'page': str(page), 'size': str(self.PAGE_SIZE)}
        if category:
            params['categoryId'] = category
        payload = self._payload(self._request('/video', params))
        rows = self._rows(payload)
        if rows is None or len(rows) > 500:
            raise SourceError('青空目录数据格式无效')
        items = [card for card in (self._card_from(row) for row in rows) if card]
        has_more = len(rows) >= self.PAGE_SIZE
        if isinstance(payload, dict):
            total = _str(payload.get('total')).strip()
            if total.isdigit():
                try:
                    has_more = page * self.PAGE_SIZE < min(int(total), 100000000)
                except ValueError:
                    pass
        if has_more and not rows:
            raise SourceError('青空未返回应有的目录页，请重试')
        return {'items': items, 'has_more': has_more}

    def search(self, keyword, page=1):
        keyword = _str(keyword).strip()
        if not keyword or len(keyword) > 256:
            raise SourceError('青空搜索关键词无效')
        page = max(1, min(100000, int(page) if page else 1))
        params = {'keyword': keyword, 'page': str(page), 'size': str(self.PAGE_SIZE)}
        rows = self._rows(self._payload(self._request('/video/search', params)))
        if rows is None:
            raise SourceError('青空搜索数据格式无效')
        items = [card for card in (self._card_from(row) for row in rows) if card]
        return {'items': items, 'has_more': len(rows) >= self.PAGE_SIZE}

    def detail(self, source_id):
        if not self._numeric(source_id):
            raise SourceError('青空剧集 ID 无效')
        row = self._payload(self._request('/video/' + quote(_str(source_id), safe='')))
        if not isinstance(row, dict):
            raise SourceError('青空详情数据格式无效')
        series = self._card_from(row)
        if series is None:
            raise SourceError('青空返回的作品信息不完整')
        if series['id'] != _str(source_id):
            raise SourceError('青空详情与请求的作品不符')
        raw = row.get('episodes')
        if not isinstance(raw, list) or len(raw) > 10000:
            raise SourceError('青空分集目录格式无效')
        episodes, seen = [], set()
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict):
                continue
            if entry.get('enabled') is False:
                continue
            episode_id = self._text(entry, 'episodeId', 'id')
            if not self._numeric(episode_id) or episode_id in seen:
                raise SourceError('青空分集目录包含无效或重复分集')
            seen.add(episode_id)
            order = index + 1
            raw_order = _str(entry.get('episodeOrder')).strip()
            if raw_order.isdigit():
                try:
                    parsed = int(raw_order)
                    if 0 < parsed <= 100000:
                        order = parsed
                except ValueError:
                    pass
            title = self._text(entry, 'episodeLabel', 'title', 'displayTitle') or '第{}集'.format(order)
            # The real URL is fetched per episode at play time (the upstream
            # play route is signed and short lived), so the id carries the
            # episode key and detail() does not hit the network per episode.
            episodes.append({'id': episode_id, 'number': order,
                             'title': title[:128], 'sid': _str(source_id)})
        episodes.sort(key=lambda ep: ep['number'])
        if not episodes:
            raise SourceError('青空暂无可播放分集')
        return {'series': series, 'episodes': episodes}

    def stream(self, episode):
        episode_id = _str(episode.get('id') or episode.get('sid') or '')
        if not self._numeric(episode_id):
            raise SourceError('青空分集信息无效，请刷新详情')
        row = self._payload(self._request(
            '/video/episode/' + quote(episode_id, safe='') + '/play',
            {'lineCode': self._LINE}))
        if not isinstance(row, dict):
            raise SourceError('青空播放数据格式无效')
        address = self._text(row, 'playUrl', 'url')
        if not address or not valid_http(address):
            raise SourceError('青空该集暂无可用播放地址（线路 {}）'.format(self._LINE))
        path = urlsplit(address).path.lower()
        if not (path.endswith('.m3u8') or path.endswith('.mp4')):
            raise SourceError('青空播放地址无效')
        return {'url': address, 'referer': self.site + '/',
                'kind': 'hls' if path.endswith('.m3u8') else 'mp4'}


# ---------------------------------------------------------------------------
# 剧果 (huangju) — JSON API, guest token, CloudFront signed cookies.
# Port of native/core/provider_huangju.go + provider_huangju_client.go
# ---------------------------------------------------------------------------

# CloudFront hands its three credentials back as three separate Set-Cookie
# headers, but some edges fold them into one comma-separated header.  Scanning
# the raw header text as well as the parsed cookies covers both, which is what
# the Go client does (provider_huangju.go:268).
_SIGNED_COOKIE = re.compile(
    r'(?:^|[,;\s])CloudFront-(Policy|Signature|Key-Pair-Id)\s*=\s*([^;,\s"\']+)')
SIGNED_COOKIE_NAMES = ('CloudFront-Policy', 'CloudFront-Signature', 'CloudFront-Key-Pair-Id')


class Huangju(SourceProvider):
    id = 'huangju'
    name = '剧果'
    site = 'https://huangju.net'
    api = 'https://api.huangju.net'
    _UA = ('Mozilla/5.0 (Linux; Android 11; Pixel 5) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/90.0.4430.91 Mobile Safari/537.36')
    PAGE_SIZE = 20

    def __init__(self, fetch):
        self.fetch = fetch
        self._token = ''

    # -- transport --------------------------------------------------------
    def _headers(self, json_body=False):
        headers = {'User-Agent': self._UA,
                   'Accept': 'application/json, text/plain, */*',
                   'Accept-Language': 'zh-CN,zh;q=0.9',
                   'Origin': self.site}
        if json_body:
            headers['Content-Type'] = 'application/json'
        if self._token:
            headers['Authorization'] = 'Bearer ' + self._token
        return headers

    def _guest_token(self):
        if self._token:
            return self._token
        device = str(uuid.uuid4())
        response = self.fetch.json_post(
            self.api + '/auth/guest', {'deviceId': device},
            headers=self._headers(json_body=True), referer=self.site + '/')
        token = ''
        if isinstance(response, dict):
            token = _str(response.get('token'))
            if not token:
                data = response.get('data')
                if isinstance(data, dict):
                    token = _str(data.get('token'))
        token = token.strip()
        # The Go client rejects a token with control characters or non-ASCII,
        # because such a value would be injected into an HTTP header.
        if not token or len(token) > 8192 or any(ord(c) <= 32 or ord(c) >= 127 for c in token):
            raise SourceError('剧果未能获取访客凭证，请稍后重试')
        self._token = token
        return token

    def _get(self, path, params=None, retry=True):
        url = self.api + path
        if params:
            url += '?' + urlencode(params)
        response = self.fetch.get(url, headers=self._headers(), referer=self.site + '/')
        if response.status in (401, 403) and retry:
            # The guest token expired: drop it and authorise once more.
            self._token = ''
            self._guest_token()
            return self._get(path, params, retry=False)
        if response.status >= 400:
            raise SourceError('剧果接口返回 HTTP {}'.format(response.status))
        return response.json()

    @staticmethod
    def _payload(value):
        """Unwrap the {code,data:...} envelope, mirroring huangjuPayload."""
        if (isinstance(value, dict) and value.get('data') is not None
                and value.get('id') is None and value.get('items') is None
                and value.get('url') is None):
            return value['data']
        return value

    # -- mapping ----------------------------------------------------------
    @staticmethod
    def _text(row, *keys):
        for key in keys:
            value = row.get(key)
            if isinstance(value, (str, int, float)) and _str(value).strip():
                return _str(value).strip()
        return ''

    @classmethod
    def _card_from(cls, row):
        if not isinstance(row, dict):
            return None
        identifier = _str(row.get('id')).strip()
        slug = _str(row.get('slug')).strip()
        title = cls._text(row, 'title', 'name')
        if not identifier.isdigit() or not title:
            return None
        # The API addresses a drama by "slug-id", not by the bare id.
        source_id = '{}-{}'.format(slug, identifier) if slug else identifier
        tags = []
        categories = row.get('categories')
        if isinstance(categories, list):
            for item in categories:
                name = item.get('name') if isinstance(item, dict) else item
                if name and _str(name) not in tags and len(tags) < 8:
                    tags.append(_str(name))
        if not tags:
            category = _str(row.get('category'))
            if category:
                tags.append(category)
        region = _str(row.get('region'))
        if region and region not in tags:
            tags.append(region)
        year = _str(row.get('year'))
        if year and year not in tags:
            tags.append(year)
        count = _str(row.get('totalEpisodes')).strip()
        badge = _str(row.get('status'))
        if badge == 'completed':
            badge = '已完结'
        if count.isdigit() and int(count) > 0:
            badge = '全{}集'.format(int(count))
        return _card(source_id, title[:512], fix_url(_str(row.get('coverUrl')), cls.site),
                     badge=badge[:64], tags=' · '.join(tags)[:200],
                     description=_str(row.get('description'))[:12000])

    # -- provider API -----------------------------------------------------
    def categories(self):
        rows = self._get('/categories')
        if not isinstance(rows, list):
            raise SourceError('剧果分类数据格式无效')
        items = [{'id': '@new', 'name': '最新'}]
        for row in rows:
            if not isinstance(row, dict):
                continue
            slug = _str(row.get('slug')).strip()
            name = _str(row.get('name')).strip()
            # "hot" is a sort order, not a real category.
            if not slug or slug == 'hot' or not name:
                continue
            items.append({'id': slug, 'name': name})
        return items

    def home(self, page, category=''):
        page = max(1, min(100000, int(page) if page else 1))
        params = {'page': str(page)}
        if not category or category == '@new':
            params['sort'] = 'new'
        else:
            params['category'] = category
        return self._listing(params, page)

    def search(self, keyword, page=1):
        keyword = _str(keyword).strip()
        if not keyword or len(keyword) > 256:
            raise SourceError('剧果搜索关键词无效')
        page = max(1, min(100000, int(page) if page else 1))
        return self._listing({'q': keyword, 'page': str(page)}, page)

    def _listing(self, params, page):
        payload = self._payload(self._get('/dramas', params))
        if not isinstance(payload, dict):
            raise SourceError('剧果列表数据格式无效')
        rows = payload.get('items')
        if not isinstance(rows, list):
            raise SourceError('剧果列表数据格式无效')
        items = [card for card in (self._card_from(row) for row in rows) if card]
        total = _str(payload.get('total')).strip()
        has_more = len(rows) >= self.PAGE_SIZE
        if total.isdigit():
            try:
                pages = (int(total) + self.PAGE_SIZE - 1) // self.PAGE_SIZE
                has_more = page < pages
            except (ValueError, ZeroDivisionError):
                pass
        return {'items': items, 'has_more': has_more}

    def detail(self, source_id):
        source_id = _str(source_id).strip()
        if not source_id or len(source_id) > 128:
            raise SourceError('剧果剧集 ID 无效')
        payload = self._payload(self._get('/dramas/' + quote(source_id, safe='')))
        if not isinstance(payload, dict):
            raise SourceError('剧果详情数据格式无效')
        series = self._card_from(payload)
        if series is None:
            raise SourceError('剧果返回的作品信息不完整')
        raw = payload.get('episodes')
        if not isinstance(raw, list) or len(raw) > 10000:
            raise SourceError('剧果分集目录格式无效')
        episodes, seen = [], set()
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict) or entry.get('playable') is False:
                continue
            episode_id = _str(entry.get('id')).strip()
            if not episode_id or episode_id in seen:
                raise SourceError('剧果分集目录包含无效或重复分集')
            seen.add(episode_id)
            order = index + 1
            raw_order = _str(entry.get('epNo')).strip()
            if raw_order.isdigit():
                try:
                    parsed = int(raw_order)
                    if 0 < parsed <= 100000:
                        order = parsed
                except ValueError:
                    pass
            episodes.append({'id': episode_id, 'number': order,
                             'title': '第{}集'.format(order), 'sid': series['id']})
        episodes.sort(key=lambda ep: ep['number'])
        if not episodes:
            raise SourceError('剧果暂无可播放分集')
        return {'series': series, 'episodes': episodes}

    @staticmethod
    def _expiry(value):
        """Normalise expiresAt: unix seconds, unix milliseconds or RFC3339."""
        text = _str(value).strip()
        if not text:
            return 0.0
        if text.isdigit():
            number = int(text)
            return number / 1000.0 if number > 100000000000 else float(number)
        cleaned = text.replace('Z', '+00:00')
        with contextlib.suppress(ValueError):
            import datetime
            return datetime.datetime.fromisoformat(cleaned).timestamp()
        return 0.0

    @classmethod
    def _credentials(cls, response):
        """Collect the three CloudFront cookies from a /play response.

        Reading them via ``dict(headers.items())`` collapses the duplicate
        Set-Cookie headers and loses two of the three values, which is exactly
        why an earlier attempt always reported "incomplete credentials".
        """
        cookies = {}
        for header in response.cookies or []:
            for match in _SIGNED_COOKIE.finditer(header):
                cookies['CloudFront-' + match.group(1)] = match.group(2)
        # Some edges fold the three into a single comma-separated header; the
        # scan above already covers that, but a value may also be quoted.
        for name in SIGNED_COOKIE_NAMES:
            value = cookies.get(name, '')
            if not value or len(value) > 8192:
                return ''
            if any(c in value for c in ',;"\\'):
                return ''
            if any(ord(c) <= 32 or ord(c) >= 127 for c in value):
                return ''
        return '; '.join('{}={}'.format(name, cookies[name]) for name in SIGNED_COOKIE_NAMES)

    def stream(self, episode):
        episode_id = _str(episode.get('id') or '').strip()
        if not episode_id or len(episode_id) > 128:
            raise SourceError('剧果分集信息无效，请刷新详情')
        response = self.fetch.get(self.api + '/play/' + quote(episode_id, safe=''),
                                  headers=self._headers(), referer=self.site + '/')
        if response.status in (401, 403):
            self._token = ''
            self._guest_token()
            response = self.fetch.get(self.api + '/play/' + quote(episode_id, safe=''),
                                      headers=self._headers(), referer=self.site + '/')
        if response.status >= 400:
            raise SourceError('剧果播放接口返回 HTTP {}'.format(response.status))
        payload = self._payload(response.json())
        if not isinstance(payload, dict):
            raise SourceError('剧果播放数据格式无效')
        address = _str(payload.get('url')).strip()
        if not valid_http(address):
            raise SourceError('剧果播放地址无效')
        expires = self._expiry(payload.get('expiresAt'))
        if expires and time.time() >= expires:
            raise SourceError('剧果媒体凭证已过期，请检查设备时间后重试')
        cookie = self._credentials(response)
        if not cookie:
            raise SourceError('剧果未返回完整的媒体凭证，请重试')
        path = urlsplit(address).path.lower()
        return {'url': address, 'referer': self.site + '/', 'cookie': cookie,
                'ua': self._UA, 'kind': 'hls' if path.endswith('.m3u8') else 'mp4'}


# ---------------------------------------------------------------------------
# 帝果 (dsd) — MacCMS HTML site with a vplayer aaencode signed path.
# Port of native/core/provider_dsd_catalog.go + provider_dsd_playback.go
# ---------------------------------------------------------------------------

class Dsd(SourceProvider):
    id = 'dsd'
    name = '帝果'
    site = 'https://www.dsd.com.se'
    _UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36')
    PAGE_SIZE = 24
    _categories = None
    _categories_at = 0.0

    def __init__(self, fetch):
        self.fetch = fetch

    # -- transport --------------------------------------------------------
    def _page(self, path, referer=None):
        url = path if path.startswith('http') else self.site + path
        return self.fetch.get_text(url, headers={'User-Agent': self._UA},
                                   referer=referer or self.site + '/')

    def categories(self):
        now = time.monotonic()
        if self._categories is not None and now - self._categories_at < 3600:
            return list(self._categories)
        body = self._page('/')
        dom = dsd.parse_dom(body)
        found, seen = [], set()
        for anchor in dom.find_all(lambda node: node.tag == 'a'):
            action, params = dsd.route_parameters(self.site + '/', anchor.attrs.get('href'))
            identifier = params.get('id', '')
            if action != 'type' or not dsd.numeric_id(identifier) or identifier in seen:
                continue
            label = anchor.text()
            if not label or len(label) > 48:
                continue
            seen.add(identifier)
            found.append({'id': identifier, 'name': label})
            if len(found) >= 32:
                break
        if not found:
            raise SourceError('帝果未返回有效的内容分类')
        Dsd._categories = found
        Dsd._categories_at = now
        return list(found)

    # -- listing ----------------------------------------------------------
    def _cards(self, body, page_url, category):
        dom = dsd.parse_dom(body)
        items, seen = [], set()
        for card in dom.find_all(lambda node: node.tag == 'a' and
                                 bool(node.classes() & {'video-item', 'video-surface'})):
            action, params = dsd.route_parameters(page_url, card.attrs.get('href'))
            identifier = params.get('id', '')
            if action not in ('play', 'detail') or not dsd.numeric_id(identifier):
                continue
            if identifier in seen:
                continue
            title = ''
            for name in ('video-desc', 'surface-title', 'video-title', 'title'):
                node = card.first(lambda item, _n=name: item.has_class(_n))
                if node is not None and node.text():
                    title = node.text()
                    break
            if not title:
                title = (card.attrs.get('title') or '').strip()
            if not title:
                image = card.first(lambda item: item.tag == 'img' and item.attrs.get('alt'))
                if image is not None:
                    title = (image.attrs.get('alt') or '').strip()
            if not title:
                raise SourceError('帝果目录缺少视频名称')
            seen.add(identifier)
            badge = ''
            hits = card.first(lambda item: bool(item.classes() & {'video-item-tag-hits', 'counts'}))
            if hits is not None and hits.text():
                badge = re.sub(r'次$', '', hits.text()).strip()
            if card.first(lambda item: bool(item.classes() & {'video-item-tag-is-vip', 'vip-tag'})):
                badge = (badge + ' VIP').strip()
            items.append(_card(identifier, title[:512], dsd.card_cover(card, page_url),
                               badge=badge[:64]))
            if len(items) > 500:
                raise SourceError('帝果目录条目过多')
        return items

    def _pages(self, body, page_url, page, category):
        """Port of the pagination check: the container must confirm the page."""
        dom = dsd.parse_dom(body)
        container = None
        for name in ('el-pagination', 'pagination', 'mac_pages'):
            container = dom.first(lambda node, _n=name: node.has_class(_n))
            if container is not None:
                break
        if container is None:
            if page != 1:
                raise SourceError('帝果未返回请求页码，请重试')
            return 1
        current = container.first(
            lambda node: (node.has_class('active') and node.has_class('number'))
            or node.has_class('page-current'))
        if current is None or dsd.positive_int(current.text()) != page:
            raise SourceError('帝果返回的页码与请求不符')
        pages = page
        for anchor in container.find_all(lambda node: node.tag == 'a'):
            action, params = dsd.route_parameters(page_url, anchor.attrs.get('href'))
            if action in ('type', 'show') and params.get('id') == category:
                pages = max(pages, dsd.positive_int(params.get('page')))
            elif action == 'search' and params.get('wd') == category:
                pages = max(pages, dsd.positive_int(params.get('page')))
        return max(pages, page)

    def home(self, page, category=''):
        page = max(1, min(1000000, int(page) if page else 1))
        if not dsd.numeric_id(category):
            raise SourceError('帝果内容分类无效')
        url = '{}/index.php/vod/type/id/{}/page/{}.html'.format(self.site, category, page)
        body = self._page(url)
        items = self._cards(body, url, category)
        pages = self._pages(body, url, page, category)
        if not items:
            dom = dsd.parse_dom(body)
            marker = dom.first(lambda node: bool(node.classes() & {
                'video-contaner', 'nvyou-wrap', 'van-list', 'search-page', 'lists'}))
            if marker is None:
                raise SourceError('帝果未返回应有的视频条目，请重试')
            if pages > page:
                raise SourceError('帝果未返回应有的视频条目，请重试')
        return {'items': items, 'has_more': page < pages}

    def search(self, keyword, page=1):
        keyword = _str(keyword).strip()
        if not keyword or len(keyword.encode('utf-8')) > 1024:
            raise SourceError('帝果搜索关键词无效')
        page = max(1, min(1000000, int(page) if page else 1))
        url = '{}/index.php/vod/search.html?{}'.format(
            self.site, urlencode({'wd': keyword, 'page': page}))
        body = self._page(url)
        items = self._cards(body, url, keyword)
        pages = self._pages(body, url, page, keyword)
        return {'items': items, 'has_more': page < pages}

    # -- detail -----------------------------------------------------------
    def _play_url(self, source_id, line, episode):
        return '{}/index.php/vod/play/id/{}/sid/{}/nid/{}.html'.format(
            self.site, source_id, line, episode)

    def _player(self, body, source_id):
        player, found, error = dsd.parse_player(body)
        if error:
            raise SourceError(error)
        if player is not None:
            if _str(player.get('id')).strip() != _str(source_id):
                raise SourceError('帝果播放器与请求视频不符')
            line = dsd.positive_int(player.get('sid'))
            episode = dsd.positive_int(player.get('nid'))
            if not line or not episode:
                raise SourceError('帝果播放器与请求视频不符')
            return player, line, episode
        if found:
            raise SourceError('帝果播放器参数格式无效')
        # No player assignment: require the page to identify the same video.
        dom = dsd.parse_dom(body)
        info = dom.first(lambda node: node.has_class('video-info'))
        if info is None:
            raise SourceError('帝果未返回所请求视频的详情')
        marker = info.first(lambda node: node.attrs.get('data-id') == str(source_id)
                            and node.has_class('btn-favs'))
        if marker is None:
            raise SourceError('帝果未返回所请求视频的详情')
        return {}, 1, 1

    def detail(self, source_id):
        source_id = _str(source_id).strip()
        if not dsd.numeric_id(source_id):
            raise SourceError('帝果视频 ID 无效')
        url = self._play_url(source_id, 1, 1)
        body = self._page(url)
        player, line, episode = self._player(body, source_id)
        dom = dsd.parse_dom(body)
        vod = player.get('vod_data') if isinstance(player.get('vod_data'), dict) else {}
        title = _str(vod.get('vod_name')).strip()
        if not title:
            info = dom.first(lambda node: node.has_class('video-info'))
            if info is not None:
                heading = info.first(lambda node: node.tag in ('h1', 'h2', 'h3'))
                if heading is not None:
                    title = heading.text()
        if not title:
            raise SourceError('帝果详情缺少视频名称')
        tags, seen = [], set()
        for value in _str(vod.get('vod_class')).split(','):
            value = value.strip()
            if value and value not in seen and len(value) <= 48 and len(tags) < 32:
                seen.add(value)
                tags.append(value)
        labels = dom.first(lambda node: node.has_class('labels'))
        if labels is not None:
            for anchor in labels.find_all(lambda node: node.tag == 'a'):
                value = anchor.text().strip()
                if value and value not in seen and len(value) <= 48 and len(tags) < 32:
                    seen.add(value)
                    tags.append(value)
        cover = dsd.cover_address(player.get('poster'), url)
        if not cover:
            box = dom.first(lambda node: node.has_class('video-box'))
            cover = dsd.card_cover(box, url) if box is not None else ''
        description = ''
        info = dom.first(lambda node: node.has_class('video-info'))
        if info is not None:
            desc = info.first(lambda node: node.has_class('desc'))
            if desc is not None:
                description = desc.text()
        episodes = self._episodes(body, dom, source_id, line, episode)
        return {'series': _card(source_id, title[:1024], cover,
                                badge='', tags=' · '.join(tags),
                                description=description[:12000]),
                'episodes': episodes}

    def _episodes(self, body, dom, source_id, line, episode):
        chapters, seen = [], set()

        def add(href, title):
            action, params = dsd.route_parameters(self._play_url(source_id, line, episode), href)
            if action != 'play' or params.get('id') != str(source_id):
                return
            sid = dsd.positive_int(params.get('sid'))
            nid = dsd.positive_int(params.get('nid'))
            if sid != line or not nid or nid in seen:
                return
            seen.add(nid)
            chapters.append({'id': '{}:{}'.format(line, nid), 'number': nid,
                             'title': (title or '第{}集'.format(nid))[:256],
                             'sid': source_id, 'line': line, 'episode': nid,
                             'page': self._play_url(source_id, line, nid),
                             'referer': self.site + '/'})

        add(self._play_url(source_id, line, episode), '')
        for anchor in dom.find_all(lambda node: node.tag == 'a' and node.has_class('play')):
            add(anchor.attrs.get('href'), anchor.text())
        player, _found, _error = dsd.parse_player(body)
        if isinstance(player, dict):
            add(player.get('link_pre'), '')
            add(player.get('link_next'), '')
        if len(chapters) > 10000:
            raise SourceError('帝果分集目录过大')
        if not chapters:
            raise SourceError('帝果未找到可用分集')
        chapters.sort(key=lambda item: item['number'])
        if len(chapters) == 1:
            chapters[0]['title'] = '正片'
        return chapters

    # -- playback ---------------------------------------------------------
    def _vplayer(self, address, page_url):
        """Sign a media path through the site's vplayer aaencode endpoint."""
        if 'sign=' in address:
            return address
        media_path = dsd.vplayer_media_path(address)
        url = '{}/addons/vplayer/?url={}&jump='.format(
            self.site.rstrip('/'), quote(media_path, safe=''))
        body = self._page(url, referer=self.site + '/')
        signed = dsd.signed_path_from_vplayer(body)
        if not signed:
            return address
        resolved = dsd.media_address(self.site.rstrip('/') + '/addons/vplayer/', signed)
        if not resolved or not dsd.is_media_url(resolved):
            return address
        return resolved

    def stream(self, episode):
        source_id = _str(episode.get('sid') or '').strip()
        line = int(episode.get('line') or 1)
        number = int(episode.get('episode') or episode.get('number') or 1)
        if not dsd.numeric_id(source_id) or line < 1 or number < 1:
            raise SourceError('帝果分集信息无效，请刷新详情')
        page_url = self._play_url(source_id, line, number)
        body = self._page(page_url)
        player, found_line, found_episode = self._player(body, source_id)
        if (found_line, found_episode) != (line, number):
            raise SourceError('帝果返回的播放地址与请求分集不符')

        trysee = dsd.positive_int(player.get('trysee'), 86400)
        if trysee:
            raise SourceError('帝果仅提供试看，暂未取得正片播放地址')

        address = _str(player.get('url')).strip()
        if address:
            try:
                address = dsd.decode_issued_address(address, player.get('encrypt'))
            except ValueError as error:
                raise SourceError(str(error)) from None
            address = dsd.media_address(page_url, address)
            if not address or not dsd.is_media_url(address):
                raise SourceError('帝果暂未提供可直接播放的媒体')
        else:
            if (line, number) != (1, 1):
                raise SourceError('帝果未提供该分集的播放地址')
            dom = dsd.parse_dom(body)
            cover = dsd.cover_address(player.get('poster'), page_url)
            if not cover:
                box = dom.first(lambda node: node.has_class('video-box'))
                cover = dsd.card_cover(box, page_url) if box is not None else ''
            address = dsd.poster_stream(cover, page_url)
            if not address:
                raise SourceError('帝果未提供播放地址，请重试或确认站源权限')

        original = address
        signed = self._vplayer(address, page_url)
        # A path that went through the vplayer signer (or already carried a
        # signature) is only served to requests coming from the signer page.
        if signed != original or 'sign=' in signed:
            referer = self.site + '/addons/vplayer/'
        else:
            referer = page_url
        path = urlsplit(signed).path.lower()
        return {'url': signed, 'referer': referer, 'ua': self._UA,
                'kind': 'hls' if path.endswith('.m3u8') else 'mp4'}


# ---------------------------------------------------------------------------
# 野果 (yeguo) — encrypted JSON API with runtime-derived crypto keys.
# Port of native/core/provider_yeguo.go + provider_yeguo_client.go
# ---------------------------------------------------------------------------

class Yeguo(SourceProvider):
    id = 'yeguo'
    name = '野果'
    site = 'https://analyze.buxefaex.cc'
    # The API host and the AES/sign material are read from the live site and
    # cached for an hour (the station rotates both).
    _categories = None
    _categories_at = 0.0
    PAGE_SIZE = 20

    def __init__(self, fetch):
        self.fetch = fetch
        self.crypto = yeguo.YeguoCrypto(fetch, self.site)

    # -- transport --------------------------------------------------------
    def _call(self, route, data=None):
        if not self.crypto.ready():
            raise SourceError('野果加密参数获取失败，请稍后重试')
        payload = {'bundleId': 'com.pwa.mater', 'version': '1.3.2',
                   'oauth_type': 'web', 'language': 'zh', 'via': 'pwa',
                   'token': '', 'oauth_id': secrets.token_hex(16),
                   'trace_id': secrets.token_hex(16)}
        if data:
            payload.update(data)
        url = self.crypto.api_base + route
        response = self.fetch.post(
            url, body=urlencode(payload),
            headers={'Content-Type': 'application/x-www-form-urlencoded',
                     'Accept': 'application/json, text/plain, */*',
                     'Origin': self.site},
            referer=self.site + '/')
        if response.status >= 400:
            raise SourceError('野果接口返回 HTTP {}'.format(response.status))
        envelope = response.json()
        if not isinstance(envelope, dict):
            raise SourceError('野果返回的数据格式无效')
        if not self.crypto.verify(envelope):
            raise SourceError('野果响应校验失败，请稍后重试')
        code = envelope.get('errcode')
        if code not in (0, '0'):
            raise SourceError('野果接口错误：{}'.format(_str(envelope.get('msg') or code)[:120]))
        body = self.crypto.decrypt(envelope.get('data'))
        if not isinstance(body, dict):
            raise SourceError('野果返回的数据格式无效')
        # The decrypted payload wraps its own status; "1" is success.
        status = _str(body.get('status')).strip()
        if status and status not in ('1', '0'):
            raise SourceError('野果接口暂不可用（{}）'.format(status))
        return body.get('data') if 'data' in body else body

    @staticmethod
    def _rows(payload):
        if isinstance(payload, list):
            return payload
        if isinstance(payload, dict):
            for key in ('list', 'items', 'records', 'rows'):
                rows = payload.get(key)
                if isinstance(rows, list):
                    return rows
        return None

    # -- mapping ----------------------------------------------------------
    @staticmethod
    def _text(row, *keys):
        for key in keys:
            value = row.get(key)
            if isinstance(value, (str, int, float)) and _str(value).strip():
                return _str(value).strip()
        return ''

    @classmethod
    def _card_from(cls, row):
        if not isinstance(row, dict):
            return None
        identifier = cls._text(row, 'video_id', 'id')
        title = cls._text(row, 'title', 'name')
        if not identifier.isdigit() or not title:
            return None
        tags = row.get('tags')
        tag_text = ''
        if isinstance(tags, list):
            tag_text = ' · '.join(_str(tag) for tag in tags[:6] if _str(tag).strip())
        elif _str(tags).strip():
            tag_text = _str(tags).strip()
        count = 0
        for key in ('episode_count', 'episodes', 'total_serial'):
            raw = _str(row.get(key)).strip()
            if raw.isdigit():
                count = max(count, int(raw))
        serialize = _str(row.get('serialize_status')).strip()
        if count > 0:
            badge = '全{}集'.format(count)
        elif serialize == '1':
            badge = '连载中'
        elif serialize == '2':
            badge = '已完结'
        else:
            badge = cls._text(row, 'play_count_text')
        return _card(identifier, title[:512],
                     fix_url(_str(row.get('cover')), cls.site),
                     badge=badge[:64], tags=tag_text[:200],
                     description=_str(row.get('description'))[:12000])

    # -- provider API -----------------------------------------------------
    def categories(self):
        now = time.monotonic()
        if self._categories is not None and now - self._categories_at < 3600:
            return list(self._categories)
        payload = self._call('/home/contentOptions')
        found = [{'id': '@new', 'name': '最新'}]
        filters = payload.get('video_filter') if isinstance(payload, dict) else None
        if isinstance(filters, dict):
            for group in ('theme', 'setting', 'background', 'time', 'recommend'):
                block = filters.get(group)
                rows = block.get('list') if isinstance(block, dict) else block
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    value = _str(row.get('value')).strip()
                    name = _str(row.get('name')).strip()
                    # "0" is the "all" pseudo-entry.
                    if not value or value == '0' or not name:
                        continue
                    found.append({'id': '{}:{}'.format(group, value), 'name': name})
                    if len(found) >= 32:
                        break
                if len(found) >= 32:
                    break
        Yeguo._categories = found
        Yeguo._categories_at = now
        return list(found)

    def home(self, page, category=''):
        page = max(1, min(100000, int(page) if page else 1))
        data = {'page': str(page), 'limit': str(self.PAGE_SIZE)}
        if category and category != '@new':
            # A category id is "group:value"; the API takes it as a filter.
            group, _, value = category.partition(':')
            if group and value:
                data[group] = value
        return self._listing('/theater/exploreList', data, page)

    def search(self, keyword, page=1):
        keyword = _str(keyword).strip()
        if not keyword or len(keyword) > 256:
            raise SourceError('野果搜索关键词无效')
        page = max(1, min(100000, int(page) if page else 1))
        return self._listing('/search/result',
                             {'keyword': keyword, 'tab': 'video', 'page': str(page)}, page)

    def _listing(self, route, data, page):
        payload = self._call(route, data)
        rows = self._rows(payload)
        if rows is None:
            raise SourceError('野果列表数据格式无效')
        items = [card for card in (self._card_from(row) for row in rows) if card]
        has_more = len(rows) >= self.PAGE_SIZE
        if isinstance(payload, dict):
            if payload.get('has_more') is True:
                has_more = True
            total = _str(payload.get('total')).strip()
            if total.isdigit():
                try:
                    has_more = page * self.PAGE_SIZE < int(total)
                except ValueError:
                    pass
        return {'items': items, 'has_more': has_more}

    def detail(self, source_id):
        source_id = _str(source_id).strip()
        if not source_id.isdigit():
            raise SourceError('野果剧集 ID 无效')
        payload = self._call('/playlet/detail',
                             {'video_id': source_id, 'id': source_id,
                              'episode_id': '0', 'related_limit': '0'})
        if not isinstance(payload, dict):
            raise SourceError('野果详情数据格式无效')
        series = self._card_from(payload)
        if series is None:
            raise SourceError('野果返回的作品信息不完整')
        raw = payload.get('episodes')
        if not isinstance(raw, list) or len(raw) > 10000:
            raise SourceError('野果分集目录格式无效')
        episodes, seen = [], set()
        for index, entry in enumerate(raw):
            if not isinstance(entry, dict) or entry.get('is_adv') is True:
                continue
            episode_id = _str(entry.get('id')).strip()
            if not episode_id.isdigit() or episode_id in seen:
                raise SourceError('野果分集目录包含无效或重复分集')
            seen.add(episode_id)
            order = index + 1
            raw_order = _str(entry.get('sort')).strip()
            if raw_order.isdigit():
                try:
                    parsed = int(raw_order)
                    if 0 < parsed <= 100000:
                        order = parsed
                except ValueError:
                    pass
            title = _str(entry.get('title')).strip() or '第{}集'.format(order)
            episodes.append({'id': episode_id, 'number': order,
                             'title': title[:128], 'sid': source_id})
        episodes.sort(key=lambda ep: ep['number'])
        if not episodes:
            raise SourceError('野果暂无可播放分集')
        return {'series': series, 'episodes': episodes}

    def stream(self, episode):
        source_id = _str(episode.get('sid') or '').strip()
        episode_id = _str(episode.get('id') or '').strip()
        if not source_id.isdigit() or not episode_id.isdigit():
            raise SourceError('野果分集信息无效，请刷新详情')
        payload = self._call('/playlet/play',
                             {'playlet_id': source_id, 'video_id': source_id,
                              'episode_id': episode_id})
        if not isinstance(payload, dict):
            raise SourceError('野果播放数据格式无效')
        # The station echoes the ids it answered for; a mismatch means the
        # reply belongs to a different episode.
        if _str(payload.get('playlet_id') or source_id).strip() != source_id:
            raise SourceError('野果返回的播放地址与请求分集不符')
        if _str(payload.get('id') or episode_id).strip() != episode_id:
            raise SourceError('野果返回的播放地址与请求分集不符')
        if payload.get('is_adv') is True:
            raise SourceError('野果未返回该集正片')
        address = ''
        for key in ('video_url', 'video_url_h265'):
            candidate = _str(payload.get(key)).strip()
            if valid_http(candidate):
                address = candidate
                break
        if not address:
            raise SourceError('野果该集暂无可用播放地址')
        path = urlsplit(address).path.lower()
        return {'url': address, 'referer': self.site + '/', 'ua': self.fetch_ua(),
                'kind': 'hls' if path.endswith('.m3u8') else 'mp4'}

    @staticmethod
    def fetch_ua():
        return _Fetch.UA


class Registry:
    def __init__(self, timeout=20, logger=None, access=None):
        self.fetch = _Fetch(timeout=timeout, logger=logger)
        self._providers = {}
        self.streams = _StreamCache()
        # Optional access layer (站源密码锁 / 用户管理). Without it every
        # registered station stays visible, which is the pre-0.5 behaviour.
        self.access = access

    def register(self, provider):
        self._providers[provider.id] = provider
        return provider

    def get(self, source_id):
        provider = self._providers.get(source_id)
        if provider is None:
            raise SourceError('站源不可用：{}'.format(source_id))
        if self.access is not None and not self.access.allows_source(source_id):
            raise SourceError('当前用户没有该站源的访问权限')
        return provider

    def all(self):
        providers = list(self._providers.values())
        if self.access is not None:
            providers = [p for p in providers if self.access.allows_source(p.id)]
        return sorted(providers, key=lambda p: p.name)

    def stream(self, source_id, episode):
        """Resolve an episode, memoizing the result for a few minutes.

        Playing episode N+1 or replaying an episode then skips the extra play
        page request, which is what makes consecutive episodes start at once.
        """
        provider = self.get(source_id)
        key = '{}|{}'.format(
            source_id,
            _str(episode.get('id') or episode.get('play_url') or episode.get('page_url')))
        cached = self.streams.get(key) if key else None
        if cached is not None:
            return cached
        value = provider.stream(episode)
        if value and value.get('url'):
            self.streams.put(key, value)
        return value

    def prefetch_streams(self, source_id, episodes, limit=2):
        """Warm the stream cache in the background (best effort, never fatal)."""
        try:
            provider = self.get(source_id)
        except SourceError:
            return
        for episode in list(episodes)[:max(0, limit)]:
            try:
                value = provider.stream(episode)
                if value and value.get('url'):
                    self.streams.put('{}|{}'.format(
                        source_id,
                        _str(episode.get('id') or episode.get('play_url') or episode.get('page_url'))), value)
            except Exception:
                break


class HuangguoAI(SourceProvider):
    """黄果 AI 短剧 — server-rendered HTML, one video per page.

    The catalogue is ``/`` plus ``/newest`` and ``/recommend``.  Each card is a
    ``hg-drama-card`` whose cover link is ``/video/<id>/``; the play page embeds
    a direct HLS URL in ``<video><source src=...>``.  There is no episode list
    to walk: every ``/video/<id>`` is a standalone short.

    The site blocks mainland IPs at the TLS layer, so requests only work when
    the add-on's ``proxy_url`` setting points at a working proxy.
    """

    id = 'huangguoai'
    name = '黄果AI'
    base = 'https://huangguoai.com'
    _UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/120 Safari/537.36')
    _categories = [
        {'id': '', 'name': '推荐'},
        {'id': 'newest', 'name': '最近上新'},
        {'id': 'recommend', 'name': '精选推荐'},
    ]
    _CARD = re.compile(r'<div[^>]*class="[^"]*hg-drama-card[^"]*"[^>]*>(.*?)</div>\s*</div>', re.S)
    _COVER = re.compile(r'<img[^>]*(?:data-src|src)="([^"]+)"', re.I)
    _LINK = re.compile(r'href="(/video/([A-Za-z0-9_-]+)/?)"')
    _TITLE = re.compile(r'class="[^"]*hg-drama-card__(?:title|name)[^"]*"[^>]*>(.*?)<', re.S)
    _EPISODE = re.compile(r'class="[^"]*hg-drama-card__episode[^"]*"[^>]*>\s*([^<]{0,24})', re.S)
    _SOURCE = re.compile(r'<source[^>]+src="([^"]+\.m3u8[^"]*)"', re.I)
    _TITLE_TAG = re.compile(r'<title[^>]*>(.*?)</title>', re.S)

    def __init__(self, fetch):
        self.fetch = fetch

    def _page(self, path):
        url = self.base + path
        return self.fetch.get_text(url, headers={'User-Agent': self._UA,
                                                 'Referer': self.base + '/'})

    def categories(self):
        return list(self._categories)

    def _cards(self, body):
        cards = []
        seen = set()
        for match in self._CARD.finditer(body):
            block = match.group(1)
            link = self._LINK.search(block)
            if not link:
                continue
            sid = link.group(2)
            if sid in seen:
                continue
            seen.add(sid)
            cover = self._COVER.search(block)
            title = self._TITLE.search(block)
            episode = self._EPISODE.search(block)
            label = ''
            if title:
                label = clean_html(title.group(1))
            if not label:
                alt = re.search(r'alt="([^"]+)"', block)
                label = clean_html(alt.group(1)) if alt else sid
            cards.append(_card(sid, label[:200],
                               fix_url(cover.group(1), self.base) if cover else '',
                               badge=clean_html(episode.group(1))[:32] if episode else ''))
        return cards

    def home(self, page, category=''):
        if page > 1:
            # The listing is not paginated server-side; report "no more".
            return {'items': [], 'has_more': False}
        path = '/' if not category else '/{}'.format(category)
        return {'items': self._cards(self._page(path)), 'has_more': False}

    def search(self, keyword, page=1):
        if page > 1:
            return {'items': [], 'has_more': False}
        # No search endpoint: filter what the front page already returned.
        needle = _str(keyword).lower()
        items = [c for c in self._cards(self._page('/')) if needle in c['title'].lower()]
        return {'items': items, 'has_more': False}

    def detail(self, source_id):
        source_id = _str(source_id)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', source_id):
            raise SourceError('黄果AI 剧集编号无效')
        body = self._page('/video/{}/'.format(source_id))
        title = ''
        match = self._TITLE_TAG.search(body)
        if match:
            title = clean_html(match.group(1)).split(' - ')[0].strip()
        cover = ''
        poster = re.search(r'poster="([^"]+)"', body)
        if poster:
            cover = fix_url(poster.group(1), self.base)
        card = _card(source_id, title or source_id, cover)
        episode = {'id': source_id, 'title': title or '正片',
                   'play_url': '/video/{}/'.format(source_id),
                   'page_url': self.base + '/video/{}/'.format(source_id)}
        return {'series': card, 'episodes': [episode]}

    def stream(self, episode):
        page_url = _str(episode.get('page_url')) or self.base + '/video/{}/'.format(
            _str(episode.get('id')))
        body = self.fetch.get_text(page_url, headers={'User-Agent': self._UA,
                                                     'Referer': self.base + '/'})
        found = self._SOURCE.search(body)
        if not found:
            raise SourceError('黄果AI 未找到播放地址（该集可能需要会员）')
        url = found.group(1).replace('&amp;', '&')
        return {'url': url, 'kind': 'hls', 'referer': self.base + '/',
                'ua': self._UA}


class HuangguoVideo(SourceProvider):
    """黄果视频 — series/video pages with a master.m3u8 per episode.

    ``/series/<id>`` lists episodes as ``/video/<id>`` links; each video page
    carries the stream in a ``data-`` attribute
    (``/uploads/content/video/<n>/master.m3u8``).  Ids are alphanumeric, not
    numeric.  Like 黄果AI this site needs the proxy setting to reach.
    """

    id = 'huangguo-video'
    name = '黄果视频'
    base = 'https://huangguo.video'
    _UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
           '(KHTML, like Gecko) Chrome/120 Safari/537.36')
    _categories = [
        {'id': '', 'name': '首页'},
        {'id': 'videos?category=all', 'name': '全部'},
        {'id': 'videos?category=1', 'name': '分类一'},
        {'id': 'videos?category=2', 'name': '分类二'},
        {'id': 'videos?category=3', 'name': '分类三'},
        {'id': 'videos?category=4', 'name': '分类四'},
        {'id': 'ranking', 'name': '排行榜'},
    ]
    _SERIES_LINK = re.compile(r'href="(/series/([A-Za-z0-9_-]+))"[^>]*>(.*?)</a>', re.S)
    _VIDEO_LINK = re.compile(r'href="(/video/([A-Za-z0-9_-]+))"')
    _TITLE_TAG = re.compile(r'<title[^>]*>(.*?)</title>', re.S)
    _MASTER = re.compile(r'["\'](/?uploads/content/video/[^"\']+\.m3u8[^"\']*)["\']')
    _ANY_M3U8 = re.compile(r'["\'](https?://[^"\']+\.m3u8[^"\']*)["\']')

    def __init__(self, fetch):
        self.fetch = fetch

    def _page(self, path):
        url = path if path.startswith('http') else self.base + '/' + path.lstrip('/')
        return self.fetch.get_text(url, headers={'User-Agent': self._UA,
                                                 'Referer': self.base + '/'})

    def categories(self):
        return list(self._categories)

    @staticmethod
    def _clean_anchor(text):
        text = re.sub(r'<[^>]+>', ' ', text or '')
        return ' '.join(clean_html(text).split())

    def _series_cards(self, body):
        cards = []
        seen = set()
        for match in self._SERIES_LINK.finditer(body):
            sid = match.group(2)
            if sid in seen:
                continue
            seen.add(sid)
            label = self._clean_anchor(match.group(3))
            badge = ''
            # The anchor text looks like "会员更新至第1集极寒降临" or
            # "更新至第10集领主的驯龙日记": peel the update badge off the front.
            found = re.match(
                r'\s*((?:会员)?\s*更新至第\s*\d+\s*集|全\s*\d+\s*集)\s*', label)
            if found:
                badge = found.group(1).strip()
                label = label[found.end():].strip()
            if not label:
                continue
            cards.append(_card(sid, label[:200], '', badge=badge))
        return cards

    def home(self, page, category=''):
        if page > 1:
            return {'items': [], 'has_more': False}
        body = self._page('/' if not category else '/' + category)
        items = self._series_cards(body)
        if not items:
            # Some listing pages show videos rather than series.
            items = [_card(sid, self._clean_anchor(t)[:200] or sid, '')
                     for _href, sid, t in
                     ((m.group(1), m.group(2), '') for m in self._VIDEO_LINK.finditer(body))]
        return {'items': items, 'has_more': False}

    def search(self, keyword, page=1):
        if page > 1:
            return {'items': [], 'has_more': False}
        needle = _str(keyword).lower()
        items = [c for c in self.home(1).get('items', []) if needle in c['title'].lower()]
        return {'items': items, 'has_more': False}

    def detail(self, source_id):
        source_id = _str(source_id)
        if not re.fullmatch(r'[A-Za-z0-9_-]{1,32}', source_id):
            raise SourceError('黄果视频剧集编号无效')
        body = self._page('/series/{}'.format(source_id))
        title = ''
        match = self._TITLE_TAG.search(body)
        if match:
            title = clean_html(match.group(1)).split(' · ')[0].strip()
        cover = ''
        poster = re.search(r'(/uploads/lib/series/[^"\']+\.(?:webp|jpg|png))', body)
        if poster:
            cover = fix_url(poster.group(1), self.base)
        episodes = []
        seen = set()
        for match in self._VIDEO_LINK.finditer(body):
            vid = match.group(2)
            if vid in seen:
                continue
            seen.add(vid)
            episodes.append({'id': vid, 'title': '第{}集'.format(len(episodes) + 1),
                             'page_url': '{}/video/{}'.format(self.base, vid)})
        if not episodes:
            raise SourceError('黄果视频未找到分集')
        return {'series': _card(source_id, title or source_id, cover),
                'episodes': episodes}

    def stream(self, episode):
        page_url = _str(episode.get('page_url'))
        if not page_url:
            page_url = '{}/video/{}'.format(self.base, _str(episode.get('id')))
        body = self._page(page_url)
        found = self._MASTER.search(body)
        if found:
            path = found.group(1)
            url = path if path.startswith('http') else self.base + path
        else:
            other = self._ANY_M3U8.search(body)
            if not other:
                raise SourceError('黄果视频未找到播放地址（该集可能需要会员）')
            url = other.group(1)
        return {'url': url, 'kind': 'hls', 'referer': self.base + '/',
                'ua': self._UA}


def build_registry(timeout=20, logger=None, access=None):
    registry = Registry(timeout=timeout, logger=logger, access=access)
    registry.register(Hanxiaoquan(registry.fetch))
    registry.register(Guipian(registry.fetch))
    registry.register(Sorani(registry.fetch))
    registry.register(Huangju(registry.fetch))
    registry.register(Dsd(registry.fetch))
    registry.register(Yeguo(registry.fetch))
    registry.register(Huangdou(registry.fetch))
    registry.register(HuangguoAI(registry.fetch))
    registry.register(HuangguoVideo(registry.fetch))
    return registry
