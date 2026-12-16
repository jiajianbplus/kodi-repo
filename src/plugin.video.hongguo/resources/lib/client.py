# SPDX-License-Identifier: GPL-3.0-only
"""Direct Hongguo content client, ported from N3urda/hongguoTV.

Based on ContentRepository.kt and ComicRank.kt.  No server, Node.js process,
account password or Kodi import is required.  The upstream anonymous API may
change independently of the add-on.
"""
import base64
import hashlib
import json
import os
import re
import socket
import tempfile
import time
import zlib
from html import unescape
from html.parser import HTMLParser
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import Request

from .net import urlopen
from .signer import Signer, SignedRequest, encode
from .vendor_constants import DEVICE, VIDEO_UA, TAB_UA
from .device_register import DeviceRegistry, REGISTER_UA as APP_REGISTER_UA
from . import signer_player

SITE = 'https://hongguoduanju.com'
SEARCH_API = 'https://api5-normal-sinfonlinea.fqnovel.com/reading/bookapi/search/tab/v'
# Canonical playback model endpoint (tsukiyo-zero/hongguoTV current path):
#   GET /reading/bookapi/video_tab/multi_video_model/v1/  signed with the player
#   envelope and the registered device identity.  This is the path that returns a
#   real model for registered devices; the old POST `novel/player/...` paths are
#   only kept as a fallback for transient GET outages.
MODEL_API = 'https://api5-normal-sinfonlineb.fqnovel.com/reading/bookapi/video_tab/multi_video_model/v1/'
MODEL_API_LEGACY = 'https://api5-normal-sinfonlineb.fqnovel.com/novel/player/multi_video_model/v1/'
# Candidate hosts tried (in order) for the video_tab GET.  Upstream rotates them
# by region; a dead host returns 5xx/timeout and we move on.
MODEL_HOSTS = (
    # Upstream PlayRetryPlan (hongguoTV 0.16.29+): note the hl/lf hosts do NOT
    # carry the "sinfonline" segment; the old names no longer resolve.
    'api5-normal-sinfonlineb.fqnovel.com',
    'api5-normal-hl.fqnovel.com',
    'api5-normal-lf.fqnovel.com',
)
APP_DANMAKU_UA = ('com.phoenix.read/73532 (Linux; U; Android 16; zh_CN; 25053RT47C; '
                  'Build/BP2A.250605.031.A3; Cronet/TTNetVersion:04657795 2026-01-23 '
                  'QuicVersion:c67e9834 2025-09-08)')
DANMAKU_API = 'https://api5-normal-sinfonlineb.fqnovel.com/novel/commentapi/comment/list'
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
_ID = re.compile(r'^[0-9]{1,30}$')
_CURSOR_TTL = 300
_CURSOR_LIMIT = 100


class HongguoError(Exception):
    """A user-readable network, service or content-format error."""


class _TransientError(HongguoError):
    """A failure worth retrying after a short backoff (flaky network / 5xx)."""


class SearchSessionExpired(HongguoError):
    def __init__(self):
        super().__init__('搜索结果已过期，请从第 1 页重新搜索')


def _str(value):
    return '' if value is None else str(value).strip()


def _int(value, default=0):
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return default


def _obj(value):
    return value if isinstance(value, dict) else {}


def _objects(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def clean_url(value):
    return unescape(re.sub(r'\\u002[fF]', '/', _str(value)).replace('\\u0026', '&').replace('\\/', '/'))


def _valid_http_url(value, https_only=False):
    try:
        parsed = urlsplit(value)
        return parsed.scheme in (('https',) if https_only else ('http', 'https')) and bool(parsed.hostname)
    except ValueError:
        return False


def _json(value, message):
    if isinstance(value, dict):
        return value
    try:
        result = json.loads(value)
    except (TypeError, ValueError, RecursionError):
        raise HongguoError(message) from None
    if not isinstance(result, dict):
        raise HongguoError(message)
    return result


def extract_router(html):
    """Decode the embedded JSON without evaluating website JavaScript."""
    marker = html.find('_ROUTER_DATA')
    if marker < 0:
        raise HongguoError('页面没有内容数据，网站可能暂时受限或已变更')
    start = html.find('{', marker)
    if start < 0:
        raise HongguoError('页面数据格式错误')
    try:
        value, _ = json.JSONDecoder().raw_decode(html, start)
    except (ValueError, RecursionError):
        raise HongguoError('页面数据不完整或格式已变化') from None
    if not isinstance(value, dict):
        raise HongguoError('页面数据格式错误')
    return value


def quality_number(value):
    value = _str(value)
    match = re.search(r'2160|1440|1080|720|576|540|480|360', value)
    if match:
        return int(match.group(0))
    return {'1920': 1080, '1280': 720, '1024': 576,
            '854': 480, '640': 360}.get(value, _int(value))


def _tags(value):
    if not isinstance(value, list):
        return _str(value)
    return ' · '.join(_str(item.get('name')) if isinstance(item, dict) else _str(item)
                      for item in value[:5])


def _card(item):
    obj = _obj(item.get('video_data')) or item
    count = _int(obj.get('episode_cnt'), _int(_obj(obj.get('series_episode_info')).get('episode_cnt')))
    return {
        'id': _str(obj.get('series_id')),
        'title': _str(obj.get('series_name') or obj.get('series_title') or item.get('name') or obj.get('title')),
        'cover': clean_url(obj.get('series_cover') or obj.get('cover')),
        'description': _str(obj.get('series_intro') or obj.get('description')),
        'badge': _str(obj.get('episode_right_text')) or ('全 {} 集'.format(count) if count > 0 else ''),
        'tags': _tags(obj.get('tags') or obj.get('category_list') or []),
    }


def _valid(rows):
    seen, items = set(), []
    for row in rows:
        identifier = row.get('id', '')
        if _ID.fullmatch(identifier) and row.get('title') and identifier not in seen:
            seen.add(identifier)
            items.append(row)
    return items


class _Node:
    def __init__(self, tag, attrs):
        self.tag, self.attrs, self.children = tag, dict(attrs), []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, _Node):
                yield from child.walk()

    def text(self):
        return ' '.join(''.join(child.text() if isinstance(child, _Node) else child
                                for child in self.children).split())

    def find(self, predicate):
        return next((node for node in self.walk() if predicate(node)), None)


class _RankHTML(HTMLParser):
    """Collect only serialized rank payloads and rendered rank cards/paging."""
    _VOID = {'area', 'base', 'br', 'col', 'embed', 'hr', 'img', 'input', 'link',
             'meta', 'param', 'source', 'track', 'wbr'}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.scripts, self.cards, self.paging, self.stack = [], [], None, []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'script' and 'data-fn-name' in attrs and 'data-fn-args' in attrs:
            self.scripts.append(attrs)
        capture = self.stack or (tag == 'article' and attrs.get('aria-labelledby', '').startswith('rank-title-')) \
            or (tag == 'nav' and attrs.get('aria-label') == '榜单分页')
        if capture:
            node = _Node(tag, attrs)
            if self.stack:
                self.stack[-1].children.append(node)
            elif tag == 'article':
                self.cards.append(node)
            elif tag == 'nav':
                self.paging = node
            if tag not in self._VOID:
                self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in self._VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, -1, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, data):
        if self.stack:
            self.stack[-1].children.append(data)


class Client:
    def __init__(self, timeout=20, max_quality=1080, cache_dir=None, logger=None,
                 device_store=None):
        self.timeout = max(5, min(60, _int(timeout, 20)))
        self.max_quality = max(360, min(2160, _int(max_quality, 1080)))
        self.cache_dir = os.fspath(cache_dir) if cache_dir is not None else None
        self.logger = logger
        self.signer = Signer()
        self._cursors = {}
        self._clock = time.time
        # Upstream rejects the legacy hard-coded device id (empty body / 110001).
        # DeviceRegistry registers a real one on first use and persists it.
        self._device = DeviceRegistry(fetch=self._register_fetch,
                                      store=device_store, clock=self._clock)

    @property
    def device_id(self):
        """Current numeric device id, shared by `device_id` and `iid`."""
        self._device.ensure()
        return self._device.device_id

    def _log(self, message):
        if self.logger:
            try:
                self.logger(message)
            except Exception:
                pass

    @staticmethod
    def _page(page):
        if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= 100:
            raise HongguoError('页码必须在 1 至 100 之间')

    # Supported official content types / routes discovered from the live site.
    _CONTENT_TYPES = frozenset((
        'short',          # default short drama home /category?tab=1&sort_type=1
        'comic',          # synonym for comic-drama ranking
        'comic-drama',    # /rank/hot-comic-drama
        'ai-drama',       # /category/ai-drama and /rank/hot-ai-drama
        'real-drama',     # /category/real-drama and /rank/hot-real-drama
    ))
    _RANK_KEYS = {
        'comic': 'hot-comic-drama',
        'comic-drama': 'hot-comic-drama',
        'ai-drama': 'hot-ai-drama',
        'real-drama': 'hot-real-drama',
        'short': 'hot-drama',
    }
    _CATEGORY_PATH = {
        'short': '/category?tab=1&sort_type=1',
        'ai-drama': '/category/ai-drama',
        'real-drama': '/category/real-drama',
    }

    # --- 分类浏览 -------------------------------------------------------
    # Only ``tab`` is honoured by the server.  Verified against the live site
    # by diffing returned series ids: sort_type is ignored (every value falls
    # back to 1) and the page's genre selector ids (category / category_ids /
    # topic / gender / time) all return the unfiltered first page.  Exposing
    # them would create menu entries that silently do nothing, so they are not
    # offered.
    _BROWSE_TABS = {
        'real': ('1', '真人剧'),
        'comic': ('2', '漫画'),
        'ai': ('ai', 'AI 短剧'),
    }

    @staticmethod
    def browse_tabs():
        return [(key, label) for key, (_, label) in Client._BROWSE_TABS.items()]

    @staticmethod
    def _browse_route(tab):
        entry = Client._BROWSE_TABS.get(tab)
        if entry is None:
            raise HongguoError('分类无效')
        value = entry[0]
        if value == 'ai':
            return '/category/ai-drama'
        return '/category?tab={}&sort_type=1'.format(value)

    @staticmethod
    def _type(content_type):
        if content_type not in Client._CONTENT_TYPES:
            raise HongguoError('内容类型无效')

    @staticmethod
    def _id(identifier):
        identifier = _str(identifier)
        if not _ID.fullmatch(identifier):
            raise HongguoError('剧集编号无效')
        return identifier

    # A single transient read is retried with short backoff; flaky home WLANs
    # and momentary upstream hiccups are common and do not warrant a hard fail.
    _RETRIES = 3
    _RETRYABLE_STATUS = frozenset((429, 500, 502, 503, 504))

    def _register_fetch(self, url, headers, body):
        """POST the device-registration payload; returns (text, headers).

        Unlike the old plaintext-JSON registration, the new protocol posts a
        ``ttEncrypt(gzip(JSON))`` binary blob and the response sets cookies we
        must replay.  ``headers`` already carries the registration headers
        (including Content-Type and x-ss-stub) built by DeviceRegistry.
        """
        request = Request(url, data=body, headers=headers)
        with urlopen(request, timeout=self.timeout) as response:
            return response.read(262144).decode('utf-8', errors='replace'), response.headers

    def _device_query(self, extra=None):
        """Query parameters carrying the registered device pair."""
        device_id = self.device_id
        values = dict(DEVICE)
        values['device_id'] = device_id
        values['iid'] = device_id
        if extra:
            values.update(extra)
        return values

    def _player_values(self):
        """Signed-player query values bound to the registered device.

        The v5 envelope mirrors MobilePlayback.query(currentApp=true) of app
        7.4.7.32 (hongguoTV 0.16.30+); the medusa f7/f14 fields follow
        version_name, so this must be the current app version.
        """
        device_id = self.device_id
        values = dict(DEVICE)
        values.update({
            'version_code': '74732', 'manifest_version_code': '74732',
            'update_version_code': '74732', 'pv_player': '74732',
            'version_name': '7.4.7.32',
            'device_type': '25053RT47C', 'device_brand': 'Redmi',
            'os_version': '16', 'os_api': '36', 'channel': 'update_64',
        })
        values['device_id'] = device_id
        values['iid'] = self._device.install_id or device_id
        if self._device.cdid:
            values['cdid'] = self._device.cdid
        return values

    def _fetch(self, url, signed=None):
        """One HTTP attempt; transient failures raise _TransientError."""
        headers = {'User-Agent': VIDEO_UA, 'Accept-Language': 'zh-CN,zh;q=0.9',
                   'Accept-Encoding': 'gzip, deflate, identity'}
        data = None
        if signed is not None:
            headers.update(signed.headers)
            data = signed.body
        request = Request(url, data=data, headers=headers)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                length = _int(response.headers.get('Content-Length'))
                if length > MAX_RESPONSE_BYTES:
                    raise HongguoError('内容响应过大')
                raw = response.read(MAX_RESPONSE_BYTES + 1)
                if not raw:
                    raise HongguoError('红果服务返回空响应，请稍后再试')
                if len(raw) > MAX_RESPONSE_BYTES:
                    raise HongguoError('内容响应过大')
                encoding = response.headers.get('Content-Encoding', '').strip().lower()
                if encoding in ('gzip', 'deflate'):
                    try:
                        decoder = zlib.decompressobj(31 if encoding == 'gzip' else zlib.MAX_WBITS)
                        decoded = decoder.decompress(raw, MAX_RESPONSE_BYTES + 1)
                    except zlib.error:
                        raise HongguoError('内容压缩数据异常') from None
                    if len(decoded) > MAX_RESPONSE_BYTES or decoder.unconsumed_tail:
                        raise HongguoError('内容响应过大')
                    if not decoder.eof:
                        raise HongguoError('内容响应不完整')
                    raw = decoded
                elif encoding not in ('', 'identity'):
                    raise HongguoError('内容接口返回了暂不支持的压缩格式')
                return raw.decode('utf-8', errors='replace')
        except HTTPError as exc:
            code = exc.code
            exc.close()
            if code in self._RETRYABLE_STATUS:
                raise _TransientError('内容请求暂不可用（HTTP {}）'.format(code)) from None
            raise HongguoError('内容请求失败（HTTP {}），请稍后再试'.format(code)) from None
        except (URLError, socket.timeout, TimeoutError, OSError, HTTPException):
            raise _TransientError('无法连接红果服务，请检查网络和设备时间后重试') from None

    def _text(self, url, signed=None):
        delay, last = 0.35, None
        for attempt in range(self._RETRIES):
            try:
                return self._fetch(url, signed)
            except _TransientError as error:
                last = error
                if attempt + 1 >= self._RETRIES:
                    break
                self._log('网络暂不可用，{:.0f} 秒后重试（{}/{}）'.format(
                    delay, attempt + 1, self._RETRIES - 1))
                time.sleep(delay)
                delay = min(delay * 2, 2.0)
        if last is None:
            raise HongguoError('无法连接红果服务，请检查网络和设备时间后重试')
        raise last

    def _router(self, url):
        data = extract_router(self._text(url)).get('loaderData')
        if not isinstance(data, dict):
            raise HongguoError('页面内容格式已变化')
        return data

    def home(self, page=1, content_type='short'):
        self._page(page)
        self._type(content_type)
        if content_type in ('comic', 'comic-drama'):
            return self.rank(self._RANK_KEYS[content_type], page)
        path = self._CATEGORY_PATH.get(content_type, '/category?tab=1&sort_type=1')
        if '?' in path:
            url = SITE + path + ('&page={}'.format(page) if page > 1 else '')
        else:
            url = SITE + path + '?page={}'.format(page)
        data = self._router(url)
        # The router key varies by route; try the obvious ones.
        section = (data.get('category_page') or data.get('category_$') or
                   data.get('category_{}/page'.format(content_type.replace('-', '_'))) or
                   data.get('category_{}/page'.format(content_type)))
        if not isinstance(section, dict):
            raise HongguoError('首页数据结构已变化')
        rows = section.get('recommendList')
        if rows is None:
            rows = _obj(section.get('categoryData')).get('recommendList')
        if not isinstance(rows, list):
            raise HongguoError('首页数据暂不可用')
        items = _valid(_card(row) for row in _objects(rows))
        last_page = _int(_obj(section.get('pagination')).get('totalPages'), 100)
        return {'items': items, 'has_more': bool(items) and page < min(last_page, 100)}

    def browse(self, tab, page=1):
        """Browse a real content catalogue (真人剧 / 漫画 / AI 短剧).

        Distinct from :meth:`rank`: rankings are curated "hot" charts served
        from /rank/<key>, while this walks the actual category catalogue.
        """
        self._page(page)
        path = self._browse_route(tab)
        separator = '&' if '?' in path else '?'
        url = SITE + path + ('{0}page={1}'.format(separator, page) if page > 1 else '')
        data = self._router(url)
        section = data.get('category_$') or data.get('category_page')
        if not isinstance(section, dict):
            raise HongguoError('分类数据结构已变化')
        rows = section.get('recommendList')
        if rows is None:
            rows = _obj(section.get('categoryData')).get('recommendList')
        if not isinstance(rows, list):
            raise HongguoError('分类数据暂不可用')
        items = _valid(_card(row) for row in _objects(rows))
        last_page = _int(_obj(section.get('pagination')).get('totalPages'), 100)
        return {'items': items, 'has_more': bool(items) and page < min(last_page, 100)}

    def rank(self, rank_key, page=1):
        """Fetch any official HTML ranking page (/rank/<rank_key>)."""
        self._page(page)
        if rank_key == 'hot-comic-drama':
            return self._comic_home(page)
        html = self._text(SITE + '/rank/{}?page={}'.format(rank_key, page))
        parser = _RankHTML()
        try:
            parser.feed(html)
        except (ValueError, RecursionError):
            raise HongguoError('榜单格式已变化') from None
        return self._rendered_rank(html, parser, page, rank_key)

    def search(self, keyword, page=1, content_type='short'):
        self._page(page)
        self._type(content_type)
        keyword = _str(keyword)
        if not keyword or len(keyword) > 80:
            raise HongguoError('搜索词需要包含 1 至 80 个字符')
        # App search is only known for short (11) and comic (19) tabs.
        if content_type in ('short', 'comic', 'comic-drama'):
            try:
                result = self._app_search(keyword, page, content_type)
                if result['items'] or not result['has_more']:
                    return result
            except SearchSessionExpired:
                raise
            except HongguoError:
                self._log('App 搜索暂不可用，尝试网页搜索。')
        data = self._router(SITE + '/search/' + quote(keyword, safe='~*') + '?page={}'.format(page))
        section = data.get('search_(keyword)/page') or data.get('search_page')
        if not isinstance(section, dict):
            raise HongguoError('搜索数据暂不可用')
        rows = section.get('searchList')
        if not isinstance(rows, list):
            raise HongguoError('搜索数据结构已变化')
        items = _valid(_card(row) for row in _objects(rows))
        last_page = _int(_obj(section.get('pagination')).get('totalPages'), 100)
        return {'items': items, 'has_more': bool(items) and page < min(last_page, 100)}

    @staticmethod
    def _cursor_key(content_type, keyword):
        return hashlib.sha256((content_type + '\0' + keyword).encode('utf-8')).hexdigest()

    def _load_cursors(self):
        if self.cache_dir:
            try:
                path = os.path.join(self.cache_dir, 'search_cursors.json')
                with open(path, 'rb') as handle:
                    raw = handle.read(2 * 1024 * 1024 + 1)
                data = json.loads(raw) if len(raw) <= 2 * 1024 * 1024 else {}
                if isinstance(data, dict):
                    self._cursors = data
            except (OSError, ValueError, TypeError, RecursionError):
                pass
        now = self._clock()
        self._cursors = {key: dict(value, updated_at=_int(value.get('updated_at')))
                         for key, value in self._cursors.items()
                         if isinstance(value, dict)
                         and 0 <= now - _int(value.get('updated_at')) <= _CURSOR_TTL}
        if len(self._cursors) > _CURSOR_LIMIT:
            keys = sorted(self._cursors, key=lambda key: self._cursors[key]['updated_at'], reverse=True)
            self._cursors = {key: self._cursors[key] for key in keys[:_CURSOR_LIMIT]}

    def _save_cursors(self):
        if len(self._cursors) > _CURSOR_LIMIT:
            keys = sorted(self._cursors, key=lambda key: self._cursors[key]['updated_at'], reverse=True)
            self._cursors = {key: self._cursors[key] for key in keys[:_CURSOR_LIMIT]}
        if not self.cache_dir:
            return
        temp_path = None
        try:
            os.makedirs(self.cache_dir, exist_ok=True)
            fd, temp_path = tempfile.mkstemp(prefix='.search-', suffix='.tmp', dir=self.cache_dir)
            with os.fdopen(fd, 'w', encoding='utf-8') as handle:
                json.dump(self._cursors, handle, ensure_ascii=False, separators=(',', ':'))
            os.replace(temp_path, os.path.join(self.cache_dir, 'search_cursors.json'))
        except OSError:
            self._log('无法保存搜索分页状态，请重新从第 1 页搜索。')
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass

    def _app_search(self, keyword, page, content_type):
        values = dict(DEVICE)
        for key in ('version_code', 'manifest_version_code', 'update_version_code', 'pv_player'):
            values[key] = '72232'
        values['version_name'] = '7.2.2.32'
        tab_type = 19 if content_type in ('comic', 'comic-drama') else 11
        values.update(query=keyword, count='20', offset=str((page - 1) * 20),
                      tab_type=str(tab_type), bookshelf_search_plan='4',
                      use_correct='true', user_is_login='0')
        self._load_cursors()
        key = self._cursor_key(content_type, keyword)
        if page == 1:
            self._cursors = {k: value for k, value in self._cursors.items() if not k.startswith(key + ':')}
            self._save_cursors()
        cursor = self._cursors.get('{}:{}'.format(key, page - 1))
        if content_type == 'comic' and page > 1 and cursor is None:
            raise SearchSessionExpired()
        if cursor:
            for name in ('search_id', 'passback'):
                if cursor.get(name):
                    values[name] = cursor[name]
            offset = _int(cursor.get('next_offset'), -1)
            if offset >= 0:
                values['offset'] = str(offset)
        try:
            signed = self.signer.sign(SEARCH_API, values)
        except (ValueError, OverflowError):
            raise HongguoError('无法生成搜索请求，请检查设备时间') from None
        data = _json(self._text(signed.url, signed), '搜索格式异常')
        if _int(data.get('code'), -1) != 0:
            raise HongguoError('搜索接口暂不可用')
        tabs = data.get('search_tabs')
        if not isinstance(tabs, list):
            tabs = _obj(data.get('data')).get('search_tabs')
        if not isinstance(tabs, list):
            raise HongguoError('搜索格式异常')
        tab = next((item for item in _objects(tabs) if _int(item.get('tab_type')) == tab_type), None)
        if tab is None:
            raise HongguoError(('漫剧' if content_type == 'comic' else '短剧') + '搜索暂不可用')
        items = []
        for cell in _objects(tab.get('data')):
            rows = [cell]
            if cell.get('lynx_data'):
                try:
                    rows.extend(_objects(_json(cell['lynx_data'], '搜索格式异常').get('cell_data')))
                except HongguoError:
                    pass
            for row in rows:
                videos = _objects(row.get('video_data'))
                if not videos:
                    continue
                video = videos[0]
                title = _str(_obj(_obj(row.get('search_high_light')).get('title')).get('text'))
                count = _int(video.get('episode_cnt'))
                items.append({
                    'id': _str(video.get('series_id') or row.get('book_id') or row.get('search_result_id')),
                    'title': title or _str(video.get('title') or row.get('cell_name')),
                    'cover': clean_url(video.get('cover') or video.get('cover_url')),
                    'description': _str(video.get('video_desc')),
                    'badge': '全 {} 集'.format(count) if count > 0 else _str(video.get('rec_text')),
                    'tags': _str(video.get('sub_title')),
                })
        search_id, passback = _str(tab.get('search_id')), _str(tab.get('passback'))
        if len(search_id.encode('utf-8')) > 4096 or len(passback.encode('utf-8')) > 12288:
            raise HongguoError('搜索分页信息异常')
        self._cursors['{}:{}'.format(key, page)] = {
            'search_id': search_id,
            'passback': passback,
            'next_offset': _int(tab.get('next_offset'), -1), 'updated_at': int(self._clock())}
        self._save_cursors()
        has_more = tab.get('has_more') is True or _str(tab.get('has_more')).lower() in ('true', '1')
        return {'items': _valid(items), 'has_more': has_more and page < 100}

    def _app_detail(self, series_id):
        """Series detail from the signed App endpoint (video_detail/v1).

        The web /detail page stopped embedding _ROUTER_DATA for newer series
        (the "页面没有内容数据" failure), while this App route keeps returning
        the full metadata plus the ordered episode directory and each
        episode's ``vertical`` flag.  Returns ``(card, episodes, vertical)``
        or ``None`` when every host refuses.
        """
        body = json.dumps({'series_id': series_id}).encode('utf-8')
        values = self._player_values()
        last_err = None
        for host in self._DIRECTORY_HOSTS:
            base = 'https://{}/novel/player/video_detail/v1/'.format(host)
            try:
                signed = self.signer.sign_playback_v5(base, values, body)
            except (ValueError, OverflowError):
                raise HongguoError('无法生成详情请求，请检查设备时间') from None
            try:
                payload = _json(self._playback_text(signed), '详情响应格式异常')
            except (HongguoError, _TransientError) as exc:
                last_err = str(exc)
                continue
            code = _int(payload.get('code'), _int(payload.get('Code'), -1))
            if code != 0:
                last_err = '详情接口暂不可用（错误码 {}）'.format(code)
                continue
            vd = _obj(_obj(payload.get('data')).get('video_data'))
            if not vd:
                last_err = '详情数据缺失'
                continue
            rows = [row for row in _objects(vd.get('video_list'))
                    if _ID.fullmatch(_str(row.get('vid')))]
            rows.sort(key=lambda row: (_int(row.get('vid_index'), 1 << 30),
                                       _str(row.get('vid'))))
            episodes, vertical = [], {}
            for row in rows:
                vid = _str(row.get('vid'))
                if vid in vertical:
                    continue
                vertical[vid] = row.get('vertical') is True
                episodes.append(vid)
            if not episodes:
                last_err = '分集数据缺失或异常'
                continue
            count = _int(vd.get('episode_cnt'))
            title = _str(vd.get('series_title') or vd.get('series_name'))
            if not title:
                last_err = '详情缺少标题'
                continue
            card = {
                'id': _str(vd.get('series_id_str') or vd.get('series_id')) or series_id,
                'title': title,
                'cover': clean_url(vd.get('series_cover') or vd.get('cover')),
                'description': _str(vd.get('series_intro')),
                'badge': _str(vd.get('episode_right_text')) or ('全 {} 集'.format(count) if count > 0 else ''),
                'tags': _tags(vd.get('abstract_tags') or vd.get('rec_tags') or []),
            }
            return card, episodes, vertical
        if last_err:
            self._log('video_detail failed: ' + last_err)
        return None

    def detail(self, series_id):
        series_id = self._id(series_id)
        try:
            result = self._app_detail(series_id)
        except HongguoError as exc:
            result = None
            self._log('App 详情暂不可用（{}），改用网页详情。'.format(exc))
        if result is not None:
            card, episodes, vertical = result
            card['id'] = series_id
            return {'series': card, 'episodes': episodes, 'vertical': vertical}
        data = self._router(SITE + '/detail?series_id=' + series_id)
        obj = _obj(_obj(data.get('detail_page')).get('seriesDetail'))
        if not obj:
            raise HongguoError('剧集详情暂不可用')
        # Since 2026-11-27 the web page may expose only obfuscated preview ids
        # (v1_...); keep its metadata but take the ordered directory from the
        # App API, exactly like upstream EpisodeDirectory.
        raw = obj.get('vid_list')
        episodes = [_str(value) for value in raw] if isinstance(raw, list) else []
        expected = max(_int(obj.get('episode_cnt')),
                       _int(_obj(obj.get('series_episode_info')).get('episode_cnt')))
        usable = (bool(episodes) and len(episodes) >= max(expected, 1)
                  and all(_ID.fullmatch(value) for value in episodes)
                  and len(set(episodes)) == len(episodes))
        if not usable:
            episodes = self._directory_episodes(series_id, expected)
        if not episodes:
            raise HongguoError('分集暂不可用')
        card = _card(obj)
        card['id'] = series_id
        return {'series': card, 'episodes': episodes, 'vertical': {}}

    _DIRECTORY_HOSTS = ('api5-normal-sinfonlinea.fqnovel.com',
                        'api5-normal-sinfonlineb.fqnovel.com')

    def _directory_episodes(self, series_id, expected):
        """Complete episode directory from the App API (web ids may be previews)."""
        base_values = dict(DEVICE)
        base_values.update({'book_id': series_id, 'need_version': 'true'})
        last_err = None
        for host in self._DIRECTORY_HOSTS:
            try:
                signed = self.signer.sign(
                    'https://{}/reading/bookapi/directory/all_items/v/'.format(host),
                    base_values)
            except (ValueError, OverflowError):
                raise HongguoError('无法生成分集请求，请检查设备时间') from None
            try:
                payload = _json(self._text(signed.url, signed), '分集响应格式异常')
            except (HongguoError, _TransientError) as exc:
                last_err = str(exc)
                continue
            rows = _obj(payload.get('data')).get('item_data_list')
            if not isinstance(rows, list):
                last_err = '完整分集数据缺失或异常'
                continue
            ids = [_str(_obj(row).get('item_id')) for row in rows]
            if (ids and len(ids) >= max(expected, 1)
                    and all(_ID.fullmatch(value) for value in ids)
                    and len(set(ids)) == len(ids)):
                return ids
            last_err = '完整分集数据缺失或异常'
        if last_err:
            self._log('directory failed: ' + last_err)
        return []

    def _playback_request(self, host, values, body=None):
        """Mobile V5 signed player GET (port of MobilePlayback.videoTabRequest).

        The GET is signed with an *empty* body (MD5('') enters the digests) and
        the request itself carries no body or POST headers; only x-khronos /
        x-helios / x-medusa survive the v5 envelope.
        """
        base = 'https://{}/reading/bookapi/video_tab/multi_video_model/v1/'.format(host)
        try:
            signed = self.signer.sign_playback_v5(base, values, b'')
        except (ValueError, OverflowError):
            raise HongguoError('无法生成播放请求，请检查设备时间') from None
        headers = dict(signed.headers)
        headers.pop('x-ss-stub', None)
        headers.pop('Content-Type', None)
        headers['User-Agent'] = TAB_UA
        return SignedRequest(signed.url, headers, None)

    def _legacy_playback_request(self, host, values, body):
        """Signed POST against the legacy novel/player/multi_video_model path."""
        base = 'https://{}/novel/player/multi_video_model/v1/'.format(host)
        try:
            signed = self.signer.sign_playback_v5(base, values, body)
        except (ValueError, OverflowError):
            raise HongguoError('无法生成播放请求，请检查设备时间') from None
        headers = dict(signed.headers)
        headers['User-Agent'] = VIDEO_UA
        return SignedRequest(signed.url, headers, body)

    def _playback_text(self, signed):
        """Fetch a signed player request, replaying the registration cookies."""
        from .signer import SignedRequest
        headers = dict(signed.headers)
        cookie = self._device.cookie_header()
        if cookie:
            headers['Cookie'] = cookie
        return self._text(signed.url, SignedRequest(signed.url, headers, signed.body))

    def stream(self, episode_id, max_quality=None, series_id=None):
        episode_id = self._id(episode_id)
        if not episode_id:
            raise HongguoError('分集标识无效')
        quality_cap = self.max_quality if max_quality is None else max(360, min(2160, _int(max_quality, 1080)))
        extra = {
            'video_id': episode_id, 'video_id_type': '0', 'device_level': '1',
            'need_all_video_definition': '1', 'need_mp4_align': '0',
            'use_os_player': '0', 'video_platform': '1024', 'source': '0',
            'from_video_id': '',
        }
        values = self._player_values()
        last_err = None
        data = None

        # 1) GET video_tab/multi_video_model against each candidate host.
        for host in MODEL_HOSTS:
            signed = self._playback_request(host, values | extra, None)
            try:
                data = _json(self._playback_text(signed), '播放信息格式已变化')
            except _TransientError as exc:
                last_err = str(exc)
                data = None
            else:
                if data is None:
                    continue
                code = _int(data.get('Code'), _int(data.get('code')))
                if code != 0:
                    last_err = '播放接口暂不可用（错误码 {}）'.format(code)
                    data = None
                    continue
                break

        # 2) POST legacy multi_video_model fallback (each candidate host).
        if data is None:
            payload = ('{"biz_param":{"detail_page_version":0,"device_level":3,'
                       '"disable_digg_stat":false,"need_all_video_definition":true,'
                       '"need_mp4_align":false,"use_os_player":false,'
                       '"use_server_dns":false,"video_platform":1024},'
                       '"mixed_video_id_map":{"1004":["' + episode_id + '"]}}').encode('utf-8')
            for host in MODEL_HOSTS:
                signed = self._legacy_playback_request(host, values, payload)
                try:
                    data = _json(self._playback_text(signed), '播放信息格式已变化')
                except _TransientError as exc:
                    last_err = str(exc)
                    data = None
                else:
                    if data is None:
                        continue
                    code = _int(data.get('Code'), _int(data.get('code')))
                    if code != 0:
                        last_err = '播放接口暂不可用（错误码 {}）'.format(code)
                        data = None
                        continue
                    break

        # The video_tab GET wraps the model at
        #   data.video_model_data[<episode_id>].video_model  (JSON string)
        # while the legacy POST returns data.video_model / data.video_info.
        # Normalise both into a single `model` dict with a flat `video_list`.
        data_obj = _obj(data.get('data'))
        model = None
        model_raw = data_obj.get('video_model')
        if model_raw is None and isinstance(data_obj.get('video_model_data'), dict):
            row = data_obj['video_model_data'].get(episode_id)
            if row is None and data_obj['video_model_data']:
                row = next(iter(data_obj['video_model_data'].values()), None)
            if row is not None:
                model_raw = _obj(row).get('video_model')
        if isinstance(model_raw, str):
            try:
                model = _json(model_raw, '播放模型暂不可用')
            except HongguoError:
                model = None
        elif isinstance(model_raw, dict):
            model = model_raw
        if not isinstance(model, dict):
            raise HongguoError('播放模型暂不可用')
        media_type = _str(model.get('media_type') or data_obj.get('media_type')).lower()
        if media_type in ('audio', 'music', 'listen'):
            raise HongguoError('该内容为音频（听剧），视频插件暂不支持播放')

        # The video_tab model carries `video_list` directly (a *list*); the
        # legacy POST wraps it under `video_info.data.video_list`.
        video_list = model.get('video_list')
        if isinstance(video_list, str):
            try:
                video_list = _json(video_list, '播放资源格式已变化')
            except HongguoError:
                video_list = None
        if not isinstance(video_list, (list, dict)):
            info = _obj(_obj(data_obj.get('video_info')).get('data'))
            video_list = info.get('video_list')
            if not isinstance(video_list, (list, dict)) and isinstance(data_obj.get('fallback_api'), str):
                fallback = clean_url(data_obj.get('fallback_api'))
                if _valid_http_url(fallback, https_only=True):
                    try:
                        info_response = _json(self._text(fallback), '播放资源格式已变化')
                        info = _obj(_obj(info_response.get('video_info')).get('data'))
                        video_list = info.get('video_list')
                    except (HongguoError, _TransientError):
                        video_list = None
        if not isinstance(video_list, (list, dict)) or not video_list:
            raise HongguoError('没有可用清晰度')
        if not video_list:
            raise HongguoError('没有可用清晰度')
        # `info` carries key_seed / spade_a decryption hints; the video_tab model
        # holds them at top level while the legacy POST nests them under
        # `video_info.data`.  Use whichever we resolved.
        info = _obj(model.get('video_info', model))
        candidates = []

        def _gear_quality(obj):
            # video_tab items describe resolution through `gear_des_key`, e.g.
            #   "0:MP4|1:encrypt|2:h265_hvc1|4:360p|5:normal|...|10000:105"
            # The "4:<res>p" token is the authoritative quality marker.
            raw = _str(obj.get('gear_des_key'))
            for token in raw.split('|'):
                if ':' not in token:
                    continue
                flag, value = token.split(':', 1)
                if flag == '4':
                    n = quality_number(value)
                    if n:
                        return n
            # Fall back to the numeric quality_type (40/30/20/10/1 → 360/480/540/720/1080).
            return quality_number(obj.get('quality_type') or obj.get('quality_desc')
                                  or obj.get('height') or obj.get('vheight') or obj.get('quality'))

        def _gear_codec(obj):
            # Current responses carry the codec in the "2:<codec>" token of
            # `gear_des_key`; the legacy POST used a `codec_type` field instead.
            raw = _str(obj.get('gear_des_key'))
            for token in raw.split('|'):
                if token.startswith('2:'):
                    return token[2:].strip().lower()
            return _str(obj.get('codec_type')).strip().lower()

        items = video_list if isinstance(video_list, (list, tuple)) else list(video_list.values())
        for obj in items:
            if not isinstance(obj, dict) or not obj.get('main_url'):
                continue
            # bytevc2 / bvc2 are proprietary and unplayable on Kodi; picking one
            # makes playback fail and auto-skip to the next episode, so they are
            # dropped even when nothing else fits within the quality cap.
            if _gear_codec(obj) in ('bytevc2', 'bvc2'):
                continue
            number = _gear_quality(obj)
            candidates.append((number, obj))
        candidates.sort(key=lambda row: row[0], reverse=True)
        if not candidates:
            raise HongguoError('没有兼容的播放资源，请稍后再试或选择其他剧集')
        # Prefer the best quality within the cap, then fall back to lower/higher
        # candidates in turn so a single dead URL does not block playback.
        preferred = [row for row in candidates if row[0] <= quality_cap]
        fallback = sorted([row for row in candidates if row[0] > quality_cap], key=lambda row: row[0])
        last_error = None
        for number, obj in preferred + fallback:
            try:
                url = clean_url(obj.get('main_url'))
                key = None
                if info.get('key_seed'):
                    from .media_crypto import decrypt_url
                    value = _str(info['key_seed']).replace('-', '+').replace('_', '/')
                    seed = base64.b64decode(value + '=' * (-len(value) % 4), validate=True)
                    url = decrypt_url(url, seed)
                # CENC AES-CTR key (if present) lives under `encrypt_info.spade_a`.
                encrypt_info = _obj(obj.get('encrypt_info'))
                spade = _str(encrypt_info.get('spade_a') or obj.get('spade_a'))
                if spade:
                    from .media_crypto import derive_key
                    try:
                        key = derive_key(spade)
                    except (ValueError, TypeError):
                        key = None
                if not _valid_http_url(url):
                    continue
                quality = '{}P'.format(number) if number > 0 else '自动'
                if number > quality_cap:
                    quality += '（兼容资源）'
                return {'url': url, 'key': key, 'quality': quality}
            except (ValueError, TypeError, IndexError, OverflowError):
                last_error = '播放资源解码失败，接口可能已变化'
                continue
            except OSError:
                last_error = '媒体解密组件不可用，请重启 Kodi 或在设置中运行诊断'
                continue
        raise HongguoError(last_error or '没有兼容的播放资源，请稍后再试或选择其他剧集') from None

    def probe_playback_endpoints(self):
        """Probe each known playback endpoint with a deliberately invalid id.

        This is the "why did playback stop?" self-check.  A *live* endpoint
        rejects a bogus video id with a parameter error (``100001`` /
        ``101000``), while an endpoint that is refusing our request answers
        either with the opaque business code ``110001`` or — as the upstream
        started doing — with a completely EMPTY 200 body.

        Both refusal shapes mean the same thing to the user: the request was
        rejected before it reached the business logic, so the fault is in how we
        build the request (signing / device constants), not in the chosen id.

        Returns a list of ``(label, url, code, alive)`` tuples; never raises, so
        the diagnostics dialog can always render something useful.
        """
        dummy = '1' * 19  # syntactically valid, certainly nonexistent
        profile = self._player_values()
        extra = {
            'video_id': dummy, 'video_id_type': '0', 'device_level': '1',
            'need_all_video_definition': '1', 'need_mp4_align': '0',
            'use_os_player': '0', 'video_platform': '1024', 'source': '0',
            'from_video_id': '',
        }
        shapes = (
            ('GET video_tab', MODEL_API),
            ('POST 旧接口', MODEL_API_LEGACY),
        )
        results = []
        for label, base in shapes:
            code = None
            empty = False
            try:
                if label.startswith('GET'):
                    signed = self.signer.sign_playback_v5(base, profile | extra, b'')
                    headers = dict(signed.headers)
                    headers.pop('x-ss-stub', None)
                    headers.pop('Content-Type', None)
                    signed = SignedRequest(signed.url, headers, None)
                else:
                    payload = ('{"biz_param":{"detail_page_version":0,"device_level":3,'
                               '"disable_digg_stat":false,"need_all_video_definition":true,'
                               '"need_mp4_align":false,"use_os_player":false,'
                               '"use_server_dns":false,"video_platform":1024},'
                               '"mixed_video_id_map":{"1004":["' + dummy + '"]}}').encode('utf-8')
                    signed = self.signer.sign_playback_v5(base, profile, payload)
                raw = self._playback_text(signed)
                if not raw.strip():
                    empty = True
                else:
                    data = _json(raw, '播放接口返回格式已变化')
                    code = _int(data.get('Code'), _int(data.get('code')))
            except (HongguoError, ValueError, OverflowError, OSError):
                code = None
            # 110001 / empty body == refused; a parameter error for our bogus
            # id means the route is answering normally.
            alive = (not empty) and code is not None and code != 110001
            results.append((label, base, code if not empty else 'EMPTY', alive))
        return results

    def danmaku(self, series_id, episode_id, start_ms=0, duration_ms=60000):
        """Fetch 弹幕 (danmaku) for one short-drama episode.

        The danmaku (弹幕) list endpoint lives on the app API host and is
        protected by the **same generic request signing** as the video model
        endpoint (``Signer``), not a separate comment scheme.  series_id is the
        book_id, episode_id is the played video's group_id.  Returns a list of
        ``{'time_ms': int, 'text': str}`` sorted by time, capped at 90 entries,
        de-duplicated, and filtered to ``start_ms < time <= start_ms + duration_ms``.
        Best-effort: any failure raises :class:`HongguoError` so the caller can
        decide to skip subtitles rather than crash playback.
        """
        if not _ID.fullmatch(str(series_id)):
            raise HongguoError('剧集编号无效')
        if not _ID.fullmatch(str(episode_id)):
            raise HongguoError('分集编号无效')
        series_id = str(int(series_id))
        episode_id = str(int(episode_id))
        start_ms = max(0, _int(start_ms, 0))
        duration_ms = max(1000, _int(duration_ms, 60000))

        values = dict(DEVICE)
        # The danmaku host answers for the newer app build; the generic Signer
        # still produces a valid request with these device values.
        for key in ('version_code', 'manifest_version_code', 'update_version_code'):
            values[key] = '73532'
        values['version_name'] = '7.3.5.32'
        values['aid'] = '8662'
        values['app_name'] = 'novelread'
        body = {
            'comment_source': 601,
            'server_channel': 1000,
            'group_id': episode_id,
            'group_type': 30,
            'comment_type': 20,
            'sort': 1,
            'count': 90,
            'cursor': '',
            'aid': 8662,
            'compliance_status': 0,
            'business_param': {
                'book_id': series_id,
                'start_offset_time': start_ms,
                'playlet_item_duration': duration_ms,
                'need_danmaku_guide_type': [1, 3, 4, 2],
            },
        }
        url = '{}/{}/v1/'.format(DANMAKU_API, episode_id)
        # The danmaku endpoint uses the 评论 signature scheme (app id 3019),
        # which differs from the player scheme used for video_model.
        from .signer import SignedRequest, encode
        values.setdefault('ts', str(int(self._clock())))
        values['_rticket'] = str(int(self._clock() * 1000))
        query = encode(values)
        headers = {
            'User-Agent': APP_DANMAKU_UA,
            'Accept': 'application/json; charset=utf-8',
            'Content-Type': 'application/json; charset=utf-8',
            'Comment-Source': '601',
            'Server-Channel': '1000',
        }
        try:
            headers.update(signer_player.sign_comment_headers(query))
        except Exception:
            pass
        signed = SignedRequest(url + '?' + query, headers,
                               json.dumps(body).encode('utf-8'))
        raw = self._text(signed.url, signed)
        data = _json(raw, '弹幕格式异常')
        if _int(data.get('code'), -1) != 0:
            raise HongguoError('弹幕接口暂不可用')
        items = []
        seen = set()
        end_ms = start_ms + duration_ms
        for row in _objects(_obj(data.get('data')).get('data_list')):
            comment = _obj(row.get('comment'))
            common = _obj(comment.get('common'))
            expand = _obj(comment.get('expand'))
            # Skip activity banners / force-insert promos: real flying danmaku
            # has no guide type and is not a forced-insert card.
            if expand.get('danmaku_guide_type') is not None:
                continue
            if expand.get('is_force_insert_danmaku'):
                continue
            if _str(common.get('group_id')) != episode_id:
                continue
            if _str(common.get('status')) != '1':
                continue
            position = _int(expand.get('offset_time'))
            text = _str(_obj(common.get('content')).get('text'))
            if position <= 0 or not text:
                continue
            text = re.sub(r'[\x00-\x1f\x7f]', ' ', text).strip()[:180]
            if not text:
                continue
            if position <= start_ms or position > end_ms:
                continue
            # The danmaku list omits comment_id, so de-duplicate on the
            # (position, text) pair instead of a (missing) id.
            key = (position, text)
            if key in seen:
                continue
            seen.add(key)
            items.append({'time_ms': position, 'text': text})
        items.sort(key=lambda item: item['time_ms'])
        return items[:90]

    def _comic_home(self, page):
        html = self._text(SITE + '/rank/hot-comic-drama?page={}'.format(page))
        parser = _RankHTML()
        try:
            parser.feed(html)
        except (ValueError, RecursionError):
            raise HongguoError('漫剧榜单格式已变化') from None
        for attrs in parser.scripts:
            name = attrs.get('data-fn-name')
            if name not in ('r', 'mergeLoaderData'):
                continue
            try:
                args = json.loads(attrs['data-fn-args'])
                if not isinstance(args, list) or len(args) < 2 or args[0] != 'rank_hot-comic-drama/page':
                    continue
                if name == 'r':
                    raw = args[2] if len(args) >= 3 and args[1] == 'content' else None
                else:
                    cell = next((obj for obj in _objects(args[1])
                                 if obj.get('key') == 'content' and obj.get('routerDataFnName') == 'p'), {})
                    values = cell.get('routerDataFnArgs')
                    raw = values[0] if isinstance(values, list) and values else None
                if raw is None:
                    continue
                payload = _json(raw, '漫剧榜单格式已变化')
            except (ValueError, TypeError, IndexError):
                continue
            if payload.get('isSuccess') is not True:
                raise HongguoError('漫剧榜单暂不可用')
            pagination = _obj(payload.get('pagination'))
            last_page = _int(pagination.get('totalPages'))
            if last_page < 1 or _int(pagination.get('pageNum'), page) != page:
                raise HongguoError('漫剧分页信息异常')
            if not isinstance(payload.get('rankList'), list):
                raise HongguoError('漫剧榜单格式已变化')
            items = []
            for obj in _objects(payload['rankList']):
                count = _int(obj.get('episodeCount'), len(obj.get('episodeVids', []))
                             if isinstance(obj.get('episodeVids'), list) else 0)
                items.append({'id': _str(obj.get('seriesId') or obj.get('id')), 'title': _str(obj.get('title')),
                              'cover': clean_url(obj.get('cover')), 'description': _str(obj.get('description')),
                              'badge': '全 {} 集'.format(count) if count > 0 else _str(obj.get('heatText')),
                              'tags': _tags(obj.get('tags', []))})
            items = _valid(items)
            return {'items': items, 'has_more': bool(items) and page < min(last_page, 100)}
        return self._rendered_comic_home(html, parser, page)

    @staticmethod
    def _rendered_rank(html, parser, page, rank_key):
        route_key = 'rank_{}/page'.format(rank_key)
        route = _obj(_obj(extract_router(html).get('loaderData')).get(route_key))
        # The embedded rankKey is usually the trailing theme word (comic/ai/real/empty).
        # We only enforce that page numbers line up; missing cards are the real failure.
        if _int(route.get('pageNum'), -1) != page and not parser.cards:
            raise HongguoError('榜单分页信息异常')
        items = []
        for article in parser.cards:
            heading = article.attrs.get('aria-labelledby', '')
            identifier = heading[len('rank-title-'):]
            title_node = article.find(lambda node: node.attrs.get('id') == heading)
            if title_node is None:
                continue
            image = article.find(lambda node: node.tag == 'img' and node.attrs.get('src'))
            desc = article.find(lambda node: node.tag == 'p' and 'description-' in node.attrs.get('class', ''))
            metrics = article.find(lambda node: node.tag == 'p' and 'metrics-' in node.attrs.get('class', ''))
            categories = article.find(lambda node: node.tag == 'p' and 'categories-' in node.attrs.get('class', ''))
            tags = [child.text() for child in categories.children if isinstance(child, _Node) and child.tag == 'span'] if categories else []
            items.append({'id': identifier, 'title': title_node.text(),
                          'cover': clean_url(image.attrs['src']) if image else '',
                          'description': desc.text() if desc else '', 'badge': metrics.text() if metrics else '',
                          'tags': _tags(tags)})
        items = _valid(items)
        if not items:
            raise HongguoError('页面没有榜单数据')
        paging = parser.paging
        if paging is None:
            # For single-page ranks without pagination, just return what we have.
            return {'items': items, 'has_more': False}
        current = paging.find(lambda node: node.attrs.get('aria-current') == 'page')
        if current is None or _int(current.text()) != page:
            raise HongguoError('榜单分页信息异常')
        last_page = page
        for node in paging.walk():
            if node.tag == 'a':
                match = re.search(r'[?&]page=([0-9]+)', node.attrs.get('href', ''))
                if match:
                    last_page = max(last_page, int(match.group(1)))
        return {'items': items, 'has_more': page < min(last_page, 100)}

    @staticmethod
    def _rendered_comic_home(html, parser, page):
        return Client._rendered_rank(html, parser, page, 'hot-comic-drama')
