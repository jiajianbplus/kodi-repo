# SPDX-License-Identifier: GPL-3.0-only
"""Authenticated loopback-only MP4/HLS bridge; no arbitrary-URL proxy endpoint."""
import contextlib
import hmac
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urljoin, urlsplit
from urllib.request import Request, ProxyHandler, build_opener

from . import memory_guard
from .net import urlopen as _net_urlopen
from .vendor_constants import VIDEO_UA

VERSION = '1.1.3'
STATE_FILE = 'service.json'
ID_PATTERN = re.compile(r'^[0-9]{1,30}$')
HLS_SID_PATTERN = re.compile(r'^[0-9a-f]{32}$')
LOCAL_OPENER = build_opener(ProxyHandler({}))
_URI_ATTR = re.compile(r'URI="([^"]+)"')
# A rewritten master playlist is cached for a minute; anything bigger than this
# is served without being cached so a live media playlist cannot accumulate.
MASTER_CACHE_LIMIT = 256 * 1024


class _ConnectionPool(object):
    """Keep-alive HTTPS connections, one pool per host.

    An HLS stream is hundreds of small ``.ts`` segments.  Opening a fresh TLS
    connection for every one of them costs a full handshake each time, which is
    what makes playback stutter on a TV box.  Reusing the connection removes
    that cost.  Callers fall back to the plain opener on any problem, so this
    can only speed things up, never break a working stream.
    """

    def __init__(self, max_idle=8, idle_ttl=25.0, max_total=24):
        self._max_idle = max_idle
        self._idle_ttl = idle_ttl
        self._max_total = max_total
        self._idle = {}
        self._lock = threading.Lock()

    @staticmethod
    def _key(parsed, verified):
        port = parsed.port or (443 if parsed.scheme == 'https' else 80)
        return (parsed.scheme, parsed.hostname, port, verified)

    def _take(self, key, timeout, verified):
        with self._lock:
            bucket = self._idle.get(key)
            while bucket:
                connection, deadline = bucket.pop()
                if deadline > time.monotonic():
                    return connection
                with contextlib.suppress(Exception):
                    connection.close()
            total = sum(len(value) for value in self._idle.values())
            if total >= self._max_total:
                # Never let pooled sockets grow without bound across a long
                # session; they are only ever a speed optimisation.  The
                # unlocked helper is used because the lock is not reentrant.
                self._close_locked()
        context = ssl.create_default_context() if verified else ssl._create_unverified_context()
        if key[0] == 'https':
            return http.client.HTTPSConnection(key[1], key[2], timeout=timeout, context=context)
        return http.client.HTTPConnection(key[1], key[2], timeout=timeout)

    def _give(self, key, connection):
        with self._lock:
            bucket = self._idle.setdefault(key, [])
            while len(bucket) >= self._max_idle:
                old, _ = bucket.pop()
                with contextlib.suppress(Exception):
                    old.close()
            bucket.append((connection, time.monotonic() + self._idle_ttl))

    def sweep(self):
        """Close pooled connections whose idle time has expired."""
        with self._lock:
            now = time.monotonic()
            for bucket in list(self._idle.values()):
                alive = []
                for connection, deadline in bucket:
                    if deadline > now:
                        alive.append((connection, deadline))
                    else:
                        with contextlib.suppress(Exception):
                            connection.close()
                bucket[:] = alive

    def _close_locked(self):
        """Drop every pooled connection; caller already holds ``self._lock``."""
        for bucket in self._idle.values():
            for connection, _ in bucket:
                with contextlib.suppress(Exception):
                    connection.close()
        self._idle.clear()

    def close(self):
        with self._lock:
            self._close_locked()

    def get(self, url, headers, timeout, verified=True):
        parsed = urlsplit(url)
        if not parsed.hostname:
            raise ValueError('地址无效')
        key = self._key(parsed, verified)
        path = parsed.path or '/'
        if parsed.query:
            path += '?' + parsed.query
        merged = dict(headers)
        merged['Host'] = parsed.hostname
        merged['Connection'] = 'keep-alive'
        last = None
        for attempt in (0, 1):
            connection = self._take(key, timeout, verified)
            try:
                connection.request('GET', path, headers=merged)
                response = connection.getresponse()
                body = response.read()
                ctype = response.getheader('Content-Type', '')
                if response.will_close:
                    with contextlib.suppress(Exception):
                        connection.close()
                else:
                    self._give(key, connection)
                # Keep the same contract as the urllib opener: an HTTP error
                # status is an error, not a (short) successful body.
                if response.status >= 400:
                    raise HTTPError(url, response.status, response.reason,
                                    response.getheaders(), None)
                return body, ctype
            except Exception as error:  # noqa: BLE001 - retried, then caller falls back
                last = error
                with contextlib.suppress(Exception):
                    connection.close()
                if attempt == 0:
                    continue
        raise last


_POOL = _ConnectionPool()


def _fetch_bytes(url, referer, timeout=20, cookie=None, user_agent=None):
    """Fetch raw bytes from a remote URL with optional Referer / Cookie headers.

    Prefers a pooled keep-alive connection (much faster for the many small
    HLS segments) and silently falls back to the TLS-fallback opener, which
    also covers Kodi images shipped without a CA bundle (e.g. CoreELEC).

    ``cookie`` carries the CloudFront signed cookies that 剧果 / 野果 / 黄果
    require for every segment, not just the playlist.
    """
    headers = {'User-Agent': user_agent or VIDEO_UA, 'Accept-Encoding': 'identity'}
    if referer:
        headers['Referer'] = referer
    if cookie:
        headers['Cookie'] = cookie
    try:
        return _POOL.get(url, headers, timeout)
    except HTTPError:
        # A real HTTP error status: no point retrying with the other stack.
        raise
    except Exception:
        with _net_urlopen(Request(url, headers=headers), timeout=timeout) as response:
            return response.read(), response.headers.get('Content-Type', '')


def _is_hls(body):
    return body.lstrip().startswith(b'#EXTM3U')


def _local_hls_url(local_prefix, sid, absolute_url):
    return local_prefix + '/hls/' + sid + '/' + quote(absolute_url, safe='')


def rewrite_hls(text, base_url, local_prefix, sid):
    """Rewrite every URI in an m3u8 to a local loopback URL that forwards the
    Referer, so Kodi can play the stream without per-item headers.  Relative
    URIs resolve against ``base_url``; nested playlists are handled recursively
    by the /hls route when fetched."""
    def convert(value):
        absolute = urljoin(base_url, value.strip())
        try:
            parsed = urlsplit(absolute)
        except ValueError:
            return value
        if parsed.scheme not in ('http', 'https') or not parsed.hostname:
            return value
        return _local_hls_url(local_prefix, sid, absolute)

    lines = []
    for line in text.split('\n'):
        stripped = line.strip()
        if stripped.startswith('#') and 'URI="' in line:
            lines.append(_URI_ATTR.sub(lambda m: 'URI="{}"'.format(convert(m.group(1))), line))
        elif stripped and not stripped.startswith('#'):
            lines.append(convert(stripped))
        else:
            lines.append(line)
    return '\n'.join(lines)


def safe_message(error):
    if isinstance(error, (socket.timeout, TimeoutError)):
        return '请求超时，请检查网络或在设置中增加超时时间'
    if isinstance(error, URLError):
        return '无法连接内容服务，请检查网络和设备时间'
    text = str(error) or type(error).__name__
    text = re.sub(r'https?://\S+', '[地址已隐藏]', text)
    return text[:200]


def atomic_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    temporary = path + '.' + secrets.token_hex(6) + '.tmp'
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(data, output, ensure_ascii=False, separators=(',', ':'))
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(temporary)


def read_state(profile):
    try:
        with open(os.path.join(profile, STATE_FILE), encoding='utf-8') as source:
            state = json.loads(source.read(8192))
        if not re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', state['base']):
            return None
        if not re.fullmatch(r'[0-9a-f]{64}', state['token']):
            return None
        return state
    except (OSError, ValueError, KeyError, TypeError):
        return None


def local_request(state, action, data=None, timeout=3):
    url = state['base'] + '/' + state['token'] + '/' + action
    payload = None if data is None else json.dumps(data, ensure_ascii=False).encode('utf-8')
    request = Request(url, data=payload, headers={'Content-Type': 'application/json'})
    try:
        with LOCAL_OPENER.open(request, timeout=timeout) as response:
            result = json.loads(response.read(65537).decode('utf-8'))
    except HTTPError as error:
        try:
            message = json.loads(error.read(4096).decode('utf-8')).get('error', '本机播放服务返回错误')
        except (ValueError, OSError):
            message = '本机播放服务返回错误'
        raise RuntimeError(message) from None
    if not isinstance(result, dict) or not result.get('ok'):
        raise RuntimeError('本机播放服务响应异常')
    return result


def service_alive(profile):
    state = read_state(profile)
    if not state:
        return None
    try:
        result = local_request(state, 'health', timeout=1)
        return state if result.get('version') == VERSION else None
    except (OSError, ValueError, RuntimeError):
        return None


def parse_range(value, total):
    """Return inclusive start/end/status. Reject invalid and multipart ranges."""
    if total < 1:
        raise ValueError('空视频')
    if not value:
        return 0, total - 1, 200
    match = re.fullmatch(r'bytes=(\d*)-(\d*)', value.strip())
    if not match or not any(match.groups()):
        raise ValueError('无效的视频分段范围')
    begin, end = match.groups()
    if not begin:
        suffix = int(end)
        if suffix <= 0:
            raise ValueError('无效的视频分段范围')
        return max(0, total - suffix), total - 1, 206
    begin = int(begin)
    end = min(int(end), total - 1) if end else total - 1
    if begin >= total or begin > end:
        raise ValueError('视频分段超出范围')
    return begin, end, 206


@dataclass
class Session:
    identifier: str
    remote: object
    meta: dict
    quality: str
    created: float = field(default_factory=time.monotonic)
    touched: float = field(default_factory=time.monotonic)
    readers: int = 0
    hls: object = None


class HLSSession:
    """Reverse proxy for an HLS stream: rewrites the master playlist to point
    at loopback URLs and forwards the source Referer for every child fetch."""

    def __init__(self, url, referer=None, timeout=20, cookie=None, user_agent=None):
        self.url = url
        self.referer = referer or ''
        self.timeout = max(10, min(120, int(timeout) if timeout else 20))
        # Signed-cookie stations (剧果 / 野果 / 黄果) reject any request that
        # does not carry the credential, including every segment, so it is kept
        # on the session and attached to each fetch.
        self.cookie = cookie or ''
        self.user_agent = user_agent or ''
        self.total = 0
        self._lock = threading.RLock()
        self._master = None
        self._master_at = 0.0

    def close(self):
        with self._lock:
            self._master = None

    def master(self, local_prefix, sid):
        now = time.monotonic()
        with self._lock:
            if self._master is not None and now - self._master_at < 60:
                return self._master
        body, _ = _fetch_bytes(self.url, self.referer, self.timeout,
                               self.cookie, self.user_agent)
        if not _is_hls(body):
            raise OSError('站点未返回有效 M3U8，可能需要登录或链接已失效')
        # A "master" playlist is only ever a few kB.  A station that answers
        # with a media playlist instead (some do for a single rendition) can be
        # large; refuse to hold on to it rather than caching unbounded bytes.
        if len(body) > MASTER_CACHE_LIMIT:
            return rewrite_hls(body.decode('utf-8', 'replace'), self.url, local_prefix, sid).encode('utf-8')
        text = rewrite_hls(body.decode('utf-8', 'replace'), self.url, local_prefix, sid)
        with self._lock:
            self._master = text.encode('utf-8')
            self._master_at = now
        return self._master

    def fetch(self, absolute_url, local_prefix, sid):
        """Fetch a child playlist or segment; nested playlists are rewritten."""
        body, _ = _fetch_bytes(absolute_url, self.referer, self.timeout,
                               self.cookie, self.user_agent)
        if _is_hls(body):
            text = rewrite_hls(body.decode('utf-8', 'replace'), absolute_url, local_prefix, sid)
            body = text.encode('utf-8')
        return body


class PlaybackRegistry:
    def __init__(self, client_factory, video_factory, logger=None, source_registry=None):
        self.client_factory = client_factory
        self.video_factory = video_factory
        self.logger = logger or (lambda message: None)
        self.source_registry = source_registry
        self.sessions = {}
        self.lock = threading.RLock()
        self.resolve_lock = threading.Lock()
        self.closed = False
        # Only one video is served at a time, mirroring the APK VideoProxy. The
        # active session's identifier is tracked so opening a new episode can
        # immediately reclaim the previous session's memory (closeCurrent).
        self._current_id = None
        # Short-lived memo of 红果 stream descriptors. Replaying an episode or
        # retrying after a stall then skips the signed model round-trip, which
        # is the bulk of the start-up latency.
        self._stream_memo = {}
        self._memo_lock = threading.Lock()
        self._memo_ttl = 180.0
        self._memo_max = 24
        # Watches RSS and sheds caches before the box runs out of memory.
        self.guard = memory_guard.MemoryGovernor(self, self.logger)
        # Reclaim the previous episode's arena the moment a new one is opened.
        self._episodes = 0

    def busy(self):
        """True while any session is actively being read (never disturb it)."""
        with self.lock:
            return any(session.readers for session in self.sessions.values())

    def drop_caches(self):
        """Throw away every pure speed cache; playback keeps working."""
        with self._memo_lock:
            self._stream_memo.clear()
        _POOL.sweep()
        registry = self.source_registry
        for name in ('streams',):
            cache = getattr(registry, name, None)
            if cache is not None and hasattr(cache, 'clear'):
                with contextlib.suppress(Exception):
                    cache.clear()

    def expire_all(self, min_idle=60.0):
        """Drop stale sessions when memory is critically low.

        The episode the user is *on* is never touched, even though ``readers``
        is zero between segments and while the player is buffering.  Killing it
        would turn a memory problem into "playback never starts", so only
        sessions that are neither current nor recently touched are reclaimed.
        """
        now = time.monotonic()
        with self.lock:
            victims = [session for session in self.sessions.values()
                       if not session.readers
                       and session.identifier != self._current_id
                       and now - session.touched >= min_idle]
            for session in victims:
                self.sessions.pop(session.identifier, None)
        for session in victims:
            with contextlib.suppress(Exception):
                if session.remote is not None:
                    session.remote.close()
                elif session.hls is not None:
                    session.hls.close()

    def memory_stats(self):
        return self.guard.stats()

    def check_memory(self, force=False):
        return self.guard.check(force=force)

    def _memo_get(self, key):
        with self._memo_lock:
            entry = self._stream_memo.get(key)
            if entry is None:
                return None
            stamp, value = entry
            if time.monotonic() - stamp > self._memo_ttl:
                self._stream_memo.pop(key, None)
                return None
            return value

    def _memo_put(self, key, value):
        with self._memo_lock:
            if len(self._stream_memo) >= self._memo_max:
                for stale in sorted(self._stream_memo, key=lambda k: self._stream_memo[k][0]):
                    self._stream_memo.pop(stale, None)
                    if len(self._stream_memo) < self._memo_max:
                        break
            self._stream_memo[key] = (time.monotonic(), value)

    def _meta(self, series, episode_id, number, vertical=False):
        return {
            'series': {key: str(series.get(key, ''))[:4000] for key in ('id', 'title', 'cover', 'description', 'badge', 'tags')},
            'episode_id': episode_id, 'number': number,
            'vertical': bool(vertical),
        }

    def close_current(self):
        """Drop the single active playback session and free its resources.

        Mirrors the APK VideoProxy.closeCurrent(): only one video is served at a
        time, so starting a new episode immediately reclaims the previous
        session's memory instead of letting cached sessions pile up on low-RAM TV
        boxes. A session still being read (Kodi pre-resolved the next episode
        while this one is still playing) is left for expire() to reclaim once
        reading stops, so we never break the currently playing video."""
        with self.lock:
            identifier = self._current_id
            self._current_id = None
            if not identifier:
                return
            session = self.sessions.get(identifier)
            if session is None or session.readers:
                return
            self.sessions.pop(identifier, None)
        if session.remote is not None:
            session.remote.close()
        elif session.hls is not None:
            session.hls.close()
        # Episode done: give the freed index tables and video buffers back to
        # the OS right away, instead of letting glibc keep the arena until the
        # box runs out of memory a dozen episodes later.
        memory_guard.trim()

    def _store(self, session):
        with self.lock:
            if self.closed:
                raise RuntimeError('播放服务已停止')
            # Single active session, mirroring the APK VideoProxy: opening a new
            # episode immediately reclaims the previous session's memory.
            self.close_current()
            self.sessions[session.identifier] = session
            self._current_id = session.identifier
            self._episodes += 1
        # Every few episodes, hand whatever the allocator is still holding back
        # to the OS. Doing it on each episode would be wasted work; never doing
        # it is what makes RSS climb until the box dies.
        if self._episodes % 3 == 0:
            memory_guard.trim()

    def resolve(self, data):
        timeout = max(10, min(60, int(data.get('timeout', 20))))
        series = data.get('series')
        if not isinstance(series, dict):
            raise ValueError('剧集编号无效')
        episode_id = str(data.get('episode_id', ''))
        number = int(data.get('number', 1))
        if not 1 <= number <= 20000:
            raise ValueError('集数无效')
        meta = self._meta(series, episode_id, number, bool(data.get('vertical')))
        source = data.get('source') or 'hongguo'
        with self.resolve_lock:
            if self.closed:
                raise RuntimeError('播放服务已停止')
            if source != 'hongguo' and self.source_registry is not None:
                return self._resolve_source(data, meta, timeout)
            return self._resolve_hongguo(data, meta, timeout)

    def _resolve_source(self, data, meta, timeout):
        source = data.get('source')
        registry = self.source_registry
        episode = data.get('episode') or {}
        # ``Registry.stream`` memoizes the resolved URL for a few minutes, so
        # playing the next episode (or replaying one) skips the station's play
        # page request entirely and starts immediately.
        stream = getattr(registry, 'stream', None)
        info = stream(source, episode) if callable(stream) else registry.get(source).stream(episode)
        if not isinstance(info, dict) or not info.get('url'):
            raise RuntimeError('该站源未返回有效播放地址，请刷新后重试')
        if info.get('kind') == 'hls':
            session = Session(secrets.token_hex(16), None, meta, 'HLS',
                              hls=HLSSession(info['url'], info.get('referer'), timeout,
                                             info.get('cookie'), info.get('ua')))
            self._store(session)
            return session
        remote = self.video_factory({'url': info['url'], 'key': info.get('key')}, timeout=timeout,
                                    logger=self.logger)
        try:
            remote.prepare()
        except Exception:
            remote.close()
            raise
        session = Session(secrets.token_hex(16), remote, meta, '自动')
        self._store(session)
        return session

    def _resolve_hongguo(self, data, meta, timeout):
        episode_id = str(data.get('episode_id', ''))
        if not ID_PATTERN.fullmatch(episode_id):
            raise ValueError('分集编号无效')
        # The fallback playback path needs the parent series id; it is optional
        # and only used when the primary App endpoint refuses the request.
        series_raw = data.get('series')
        if isinstance(series_raw, dict):
            series_raw = series_raw.get('id')
        series_id = str(data.get('series_id') or series_raw or '')
        if not ID_PATTERN.fullmatch(series_id):
            series_id = ''
        quality = int(data.get('max_quality', 1080))
        if quality not in (480, 720, 1080):
            raise ValueError('清晰度设置无效')
        # If the top quality cannot be opened, retry with a lower cap so a
        # single broken rendition does not block playback entirely.
        attempts = [quality] + [candidate for candidate in (720, 480) if candidate < quality]
        last_error = None
        for selected_quality in attempts:
            memo_key = (episode_id, selected_quality)
            try:
                info = self._memo_get(memo_key)
                if info is None:
                    client = self.client_factory(timeout=timeout, max_quality=selected_quality, logger=self.logger)
                    info = client.stream(episode_id, max_quality=selected_quality,
                                         series_id=series_id)
                    if isinstance(info, dict) and info.get('url'):
                        self._memo_put(memo_key, info)
                remote = self.video_factory(info, timeout=timeout, logger=self.logger)
                try:
                    remote.prepare()
                except Exception:
                    remote.close()
                    # The cached descriptor points at a stream we cannot open;
                    # drop it so the next attempt re-resolves instead of failing
                    # the same way.
                    with self._memo_lock:
                        self._stream_memo.pop(memo_key, None)
                    raise
                session = Session(secrets.token_hex(16), remote, meta, str(info.get('quality', '自动')))
                self._store(session)
                return session
            except (RuntimeError, ValueError):
                raise
            except Exception as error:
                last_error = error
                self.logger('resolve retry at {}p: {}'.format(selected_quality, type(error).__name__))
        raise last_error or RuntimeError('无法解析播放地址')

    def prefetch_hongguo(self, episode_ids, quality=1080, timeout=20):
        """Warm the 红果 stream memo in the background.

        Called while the episode list is on screen so pressing play does not
        wait for the signed model round-trip.
        """
        for episode_id in episode_ids or []:
            episode_id = str(episode_id)
            if not ID_PATTERN.fullmatch(episode_id):
                continue
            key = (episode_id, quality)
            if self._memo_get(key) is not None:
                continue
            try:
                client = self.client_factory(timeout=timeout, max_quality=quality, logger=self.logger)
                info = client.stream(episode_id, max_quality=quality)
                if isinstance(info, dict) and info.get('url'):
                    self._memo_put(key, info)
            except Exception as error:
                self.logger('hongguo prefetch failed: {}'.format(type(error).__name__))

    def _expire_locked(self, maximum=1):
        now = time.monotonic()
        for session in sorted(list(self.sessions.values()), key=lambda item: item.touched):
            if session.readers:
                continue
            # The active session is normally freed by close_current() on episode
            # switch or by release() on playback end. Kodi does not always
            # deliver those callbacks (crash, forced stop, skin quirk), so a
            # session nobody has touched for half an hour is reclaimed here too
            # -- otherwise one stale session stays resident for the whole
            # session and is exactly the leak seen after a dozen episodes.
            #
            # Only the staleness condition may retire the *current* session.
            # Reclaiming it merely because there are more than ``maximum``
            # sessions would evict the episode the user just started: during a
            # normal switch the previous episode is deliberately kept alive
            # while Kodi is still reading it, so the table holds two sessions
            # and the old one is skipped above by ``session.readers``.
            if session.identifier == self._current_id:
                if now - session.touched <= 1800:
                    continue
                self._current_id = None
            if len(self.sessions) > maximum or now - session.touched > 1800:
                self.sessions.pop(session.identifier, None)
                if session.remote is not None:
                    session.remote.close()
                elif session.hls is not None:
                    session.hls.close()

    def expire(self):
        with self.lock:
            self._expire_locked()
        _POOL.sweep()
        self.check_memory()

    @contextlib.contextmanager
    def lease(self, identifier):
        with self.lock:
            session = self.sessions.get(identifier)
            if session is None or self.closed:
                raise KeyError(identifier)
            session.readers += 1
            session.touched = time.monotonic()
        try:
            yield session
        finally:
            with self.lock:
                session.readers -= 1
                session.touched = time.monotonic()

    def playing(self, url):
        path = urlsplit(url).path
        filename = path.rsplit('/', 1)[-1]
        identifier = ''
        for suffix in ('.mp4', '.m3u8'):
            if filename.endswith(suffix):
                identifier = filename[:-len(suffix)]
                break
        with self.lock:
            session = self.sessions.get(identifier)
            if session:
                session.touched = time.monotonic()
            return session

    def release(self, url):
        """Evict the playback session mapped to a media URL immediately.

        Called when Kodi reports playback ended/stopped/errored so low-memory TV
        boxes do not accumulate cached HLS/MP4 sessions between episodes. A
        session still being read (segment in flight) is left for expire() to
        reclaim once reading stops."""
        path = urlsplit(url).path
        filename = path.rsplit('/', 1)[-1]
        identifier = ''
        for suffix in ('.mp4', '.m3u8'):
            if filename.endswith(suffix):
                identifier = filename[:-len(suffix)]
                break
        if not identifier:
            return
        with self.lock:
            session = self.sessions.get(identifier)
            if session is None or session.readers:
                return
            if self._current_id == identifier:
                self._current_id = None
            self.sessions.pop(identifier, None)
        if session.remote is not None:
            session.remote.close()
        elif session.hls is not None:
            session.hls.close()
        memory_guard.trim()

    def close(self):
        with self.lock:
            self.closed = True
            sessions, self.sessions = list(self.sessions.values()), {}
        for session in sessions:
            if session.remote is not None:
                session.remote.close()
            elif session.hls is not None:
                session.hls.close()
        # Nothing is playing any more: drop every pooled upstream connection so
        # no socket, buffer or TLS state survives the playback session.
        _POOL.close()


class LocalServer(ThreadingHTTPServer):
    daemon_threads = True
    block_on_close = False
    allow_reuse_address = False

    def __init__(self, registry):
        self.registry = registry
        self.token = secrets.token_hex(32)
        self.slots = threading.BoundedSemaphore(8)
        super().__init__(('127.0.0.1', 0), Handler)
        self.base = 'http://127.0.0.1:{}'.format(self.server_port)

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            with contextlib.suppress(OSError):
                request.sendall(b'HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def state(self):
        return {'base': self.base, 'token': self.token, 'version': VERSION, 'pid': os.getpid()}

    def media_url(self, session):
        if session.hls is not None:
            return self.base + '/' + self.token + '/media/' + session.identifier + '.m3u8'
        return self.base + '/' + self.token + '/media/' + session.identifier + '.mp4'

    def local_prefix(self):
        return self.base + '/' + self.token


class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    server_version = 'HongguoKodi'
    sys_version = ''

    def setup(self):
        super().setup()
        self.connection.settimeout(60)

    def log_message(self, format, *args):
        # BaseHTTPRequestHandler otherwise logs the bearer token in the path.
        pass

    def handle_one_request(self):
        """Swallow client-side aborts.

        Kodi stops a segment transfer the moment playback ends or seeks, which
        makes ``wfile.write`` raise.  That is expected and must not fill the log
        with tracebacks (socketserver would print one per aborted segment).
        """
        try:
            super().handle_one_request()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError,
                TimeoutError, socket.timeout):
            self.close_connection = True
        except OSError:
            # Any other socket-level failure on an already half-closed socket.
            self.close_connection = True

    def _json(self, status, payload, head=False):
        body = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        if not head:
            self.wfile.write(body)

    def _route(self):
        parts = urlsplit(self.path).path.strip('/').split('/')
        if len(parts) < 2 or not hmac.compare_digest(parts[0], self.server.token):
            self._json(403, {'ok': False, 'error': '访问口令无效'}, self.command == 'HEAD')
            return None
        origin = self.headers.get('Origin')
        if origin and origin != self.server.base:
            self._json(403, {'ok': False, 'error': '不接受跨站请求'}, self.command == 'HEAD')
            return None
        return parts[1:]

    def do_POST(self):
        route = self._route()
        if route is None:
            return
        if route == ['prefetch']:
            return self._prefetch()
        if route == ['warm']:
            return self._warm_listing()
        if route != ['resolve']:
            return self._json(404, {'ok': False, 'error': '不存在的接口'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 1 <= size <= 16384 or self.headers.get('Transfer-Encoding'):
                return self._json(413, {'ok': False, 'error': '请求大小无效'})
            body = self.rfile.read(size)
            if len(body) != size:
                raise ValueError('请求不完整')
            data = json.loads(body.decode('utf-8'))
            if not isinstance(data, dict):
                raise ValueError('请求格式无效')
            session = self.server.registry.resolve(data)
            size = session.remote.total if session.remote is not None else 0
            return self._json(200, {'ok': True, 'url': self.server.media_url(session),
                                    'quality': session.quality, 'size': size})
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception as error:
            self.server.registry.logger('resolve failed: ' + type(error).__name__)
            return self._json(502, {'ok': False, 'error': safe_message(error)})

    def _prefetch(self):
        """Warm the stream cache for the upcoming episodes (fire and forget).

        The plug-in calls this while the episode list is on screen; the service
        resolves the first episodes in its own background thread so that the
        moment the user presses play the URL is already known and playback
        starts without the usual play-page round trip.
        """
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 1 <= size <= 131072 or self.headers.get('Transfer-Encoding'):
                return self._json(413, {'ok': False, 'error': '请求大小无效'})
            data = json.loads(self.rfile.read(size).decode('utf-8'))
        except (ValueError, OSError):
            return self._json(400, {'ok': False, 'error': '请求格式无效'})
        source = str(data.get('source') or '')
        episodes = data.get('episodes')
        if not isinstance(episodes, list):
            return self._json(400, {'ok': False, 'error': '请求格式无效'})
        try:
            limit = max(1, min(4, int(data.get('limit', 2))))
        except (TypeError, ValueError):
            limit = 2
        if not source or source == 'hongguo':
            # 红果：only warm the descriptor memo, no need for a source object.
            try:
                quality = int(data.get('max_quality', 1080))
            except (TypeError, ValueError):
                quality = 1080
            worker = threading.Thread(
                target=self.server.registry.prefetch_hongguo,
                args=([str(e) for e in episodes[:limit]], quality), daemon=True)
            worker.start()
            return self._json(200, {'ok': True, 'queued': min(limit, len(episodes))})
        registry = getattr(self.server.registry, 'source_registry', None)
        if registry is None or not hasattr(registry, 'prefetch_streams'):
            return self._json(200, {'ok': True, 'queued': 0})
        worker = threading.Thread(target=registry.prefetch_streams,
                                  args=(source, episodes, limit), daemon=True)
        worker.start()
        return self._json(200, {'ok': True, 'queued': min(limit, len(episodes))})

    def _warm_listing(self):
        """Resolve a station category listing inside the long-lived service.

        A plug-in process is killed the moment it has rendered its directory, so
        a background fetch started there dies with it.  Some stations are slow
        enough on the first request (青空: about a minute per category) that this
        matters: the listing would never be cached and the screen would look
        permanently empty.  The service lives on, so the work is done here and
        the result is handed back through the listing cache.
        """
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 1 <= size <= 131072 or self.headers.get('Transfer-Encoding'):
                return self._json(413, {'ok': False, 'error': '请求大小无效'})
            data = json.loads(self.rfile.read(size).decode('utf-8'))
        except (ValueError, OSError):
            return self._json(400, {'ok': False, 'error': '请求格式无效'})
        source = str(data.get('source') or '')
        if not source or source == 'hongguo':
            return self._json(400, {'ok': False, 'error': '请求格式无效'})
        category = str(data.get('category') or '')
        try:
            page = max(1, int(data.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        registry = getattr(self.server.registry, 'source_registry', None)
        if registry is None:
            return self._json(200, {'ok': True, 'queued': 0})
        worker = threading.Thread(target=self._warm_listing_worker,
                                  args=(registry, source, category, page), daemon=True)
        worker.start()
        return self._json(200, {'ok': True, 'queued': 1})

    def _warm_listing_worker(self, registry, source, category, page):
        try:
            provider = registry.get(source)
            provider.home(page=page, category=category)
        except Exception as error:  # noqa: BLE001 - warming is best effort
            registry.fetch.log('warm listing failed: ' + type(error).__name__)

    def do_HEAD(self):
        self._get(head=True)

    def do_GET(self):
        self._get(head=False)

    def _serve_bytes(self, ctype, body, head, cache=True):
        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Connection', 'close')
        if not cache:
            self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.close_connection = True
        if not head:
            self.wfile.write(body)

    @staticmethod
    def _segment_type(url):
        path = urlsplit(url).path.lower()
        if path.endswith('.ts'):
            return 'video/mp2t'
        if path.endswith('.m4s'):
            return 'application/octet-stream'
        if path.endswith('.mp4'):
            return 'video/mp4'
        if path.endswith('.m3u8'):
            return 'application/vnd.apple.mpegurl'
        if path.endswith('.key'):
            return 'application/octet-stream'
        return 'application/octet-stream'

    def _hls_master(self, sid, head, prefix):
        try:
            with self.server.registry.lease(sid) as session:
                if session.hls is None:
                    return self._json(404, {'ok': False, 'error': '该会话不是 HLS 流'}, head)
                body = session.hls.master(prefix, sid)
        except KeyError:
            return self._json(410, {'ok': False, 'error': '播放会话已过期，请重新打开该集'}, head)
        except Exception as error:
            self.server.registry.logger('hls master failed: ' + type(error).__name__)
            return self._json(502, {'ok': False, 'error': safe_message(error)}, head)
        self._serve_bytes('application/vnd.apple.mpegurl', body, head)

    def _hls(self, sid, encoded, head, prefix):
        try:
            absolute_url = unquote(encoded)
            parsed = urlsplit(absolute_url)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise ValueError('无效的播放地址')
            with self.server.registry.lease(sid) as session:
                if session.hls is None:
                    return self._json(404, {'ok': False, 'error': '该会话不是 HLS 流'}, head)
                body = session.hls.fetch(absolute_url, prefix, sid)
        except KeyError:
            return self._json(410, {'ok': False, 'error': '播放会话已过期，请重新打开该集'}, head)
        except Exception as error:
            self.server.registry.logger('hls segment failed: ' + type(error).__name__)
            return self._json(502, {'ok': False, 'error': safe_message(error)}, head)
        self._serve_bytes(self._segment_type(absolute_url), body, head)

    def _get(self, head):
        route = self._route()
        if route is None:
            return
        if route == ['health']:
            try:
                from .media_crypto import aes_available
                crypto = bool(aes_available())
            except (ImportError, OSError, ValueError):
                crypto = False
            payload = {'ok': True, 'version': VERSION, 'crypto': crypto}
            with contextlib.suppress(Exception):
                payload['memory'] = self.server.registry.memory_stats()
            return self._json(200, payload, head)
        prefix = self.server.local_prefix()
        if len(route) == 3 and route[0] == 'hls' and HLS_SID_PATTERN.fullmatch(route[1]):
            return self._hls(route[1], route[2], head, prefix)
        if len(route) == 2 and route[0] == 'media' and re.fullmatch(r'[0-9a-f]{32}\.m3u8', route[1]):
            return self._hls_master(route[1][:-5], head, prefix)
        if len(route) != 2 or route[0] != 'media' or not re.fullmatch(r'[0-9a-f]{32}\.mp4', route[1]):
            return self._json(404, {'ok': False, 'error': '不存在的接口'}, head)
        started = False
        try:
            with self.server.registry.lease(route[1][:-4]) as session:
                total = session.remote.total
                try:
                    start, end, status = parse_range(self.headers.get('Range'), total)
                except ValueError:
                    self.send_response(416)
                    self.send_header('Content-Range', 'bytes */{}'.format(total))
                    self.send_header('Content-Length', '0')
                    self.send_header('Connection', 'close')
                    self.end_headers()
                    self.close_connection = True
                    return
                # Read a bounded first chunk before committing successful HTTP headers.
                first = b'' if head else session.remote.read(start, min(1048576, end - start + 1))
                if not head and not first:
                    raise OSError('视频分段为空')
                self.send_response(status)
                self.send_header('Content-Type', 'video/mp4')
                self.send_header('Content-Length', str(end - start + 1))
                self.send_header('Accept-Ranges', 'bytes')
                self.send_header('Cache-Control', 'no-store')
                self.send_header('Connection', 'close')
                if status == 206:
                    self.send_header('Content-Range', 'bytes {}-{}/{}'.format(start, end, total))
                self.end_headers()
                started = True
                self.close_connection = True
                if head:
                    return
                self.wfile.write(first)
                cursor = start + len(first)
                while cursor <= end:
                    chunk = session.remote.read(cursor, min(1048576, end - cursor + 1))
                    if not chunk:
                        raise OSError('视频分段读取不完整')
                    self.wfile.write(chunk)
                    cursor += len(chunk)
        except KeyError:
            self._json(410, {'ok': False, 'error': '播放会话已过期，请重新打开该集'}, head)
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except Exception as error:
            self.server.registry.logger('media failed: ' + type(error).__name__)
            self.close_connection = True
            if not started:
                self._json(502, {'ok': False, 'error': safe_message(error)}, head)
