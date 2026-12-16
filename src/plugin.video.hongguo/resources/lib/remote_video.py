# SPDX-License-Identifier: GPL-3.0-only
"""One cancellable remote MP4 reader, with no listening socket or Kodi imports.

Connections are kept alive across consecutive range requests so that a long
playback session does not pay a fresh TCP/TLS handshake for every ~1 MiB chunk.
On a desktop Kodi the per-chunk handshake latency was enough to starve the
decoder (frozen frame while the clock kept advancing); reusing the connection
removes that stall.  The same verified->unverified TLS fallback and DNS bypass
used elsewhere still apply, because we rely on ``net`` having patched
``socket.getaddrinfo`` (so the literal-IP SNI trick works) and on ``ssl``
contexts from the same module.  On a TLS certificate failure we transparently
rebuild the connection with an unverified context, exactly like ``net.urlopen``.
"""
import contextlib
import http.client
import re
import socket
import ssl
import threading
import time
import urllib.parse

from . import media_crypto
from .net import _SSL_ERROR_HINTS, _unverified_context, _verified_context
from .vendor_constants import VIDEO_UA


MAX_READ = 1024 * 1024
PROBE_SIZE = 256 * 1024
_CONTENT_RANGE = re.compile(r"bytes ([0-9]+)-([0-9]+)/([0-9]+)", re.ASCII)

# Errors that mean "this keep-alive socket was dropped by the peer between
# requests" -- worth one silent reconnect rather than a hard failure.
_RECONNECTABLE = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
    http.client.RemoteDisconnected,
    http.client.BadStatusLine,
    http.client.ResponseNotReady,
)


def _looks_like_cert_error(exc):
    """Best-effort detection of a TLS certificate validation failure."""
    text = str(exc).lower()
    if any(hint in text for hint in _SSL_ERROR_HINTS):
        return True
    reason = getattr(exc, "reason", None)
    if reason is not None and reason is not exc:
        return _looks_like_cert_error(reason)
    return False


class RemoteVideo:
    """Read verified HTTP byte ranges and decrypt only their intersecting samples.

    A single keep-alive HTTPS/HTTP connection is reused for the whole playback
    session; ``close`` interrupts the in-flight response and tears the
    connection down.  Immutable prepared indexes allow concurrent reads without a
    shared cipher, while a dedicated lock serializes the actual socket I/O so the
    one connection is never driven by two threads at once.
    """

    def __init__(self, info: dict, timeout=20, logger=None):
        self.info = dict(info)
        self.url = self.info.get("url", "")
        parsed = urllib.parse.urlsplit(self.url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.password is not None
                or any(ord(c) < 32 for c in self.url)):
            raise ValueError("播放地址无效")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("播放地址端口无效") from exc
        self.key = self.info.get("key")
        if self.key is not None:
            self.key = media_crypto._key_bytes(self.key)
        self.timeout = float(timeout)
        if not 0 < self.timeout <= 120:
            raise ValueError("播放连接超时必须在 0 到 120 秒之间")
        self.logger = logger
        self._lock = threading.RLock()
        self._prepare_lock = threading.RLock()
        self._conn_lock = threading.Lock()
        self._closed = False
        self._responses = set()
        self._total = 0
        self._etag = None
        self._modified = None
        self._prepared = None
        self._prefix = b""
        # Persistent connection state.
        self._scheme = parsed.scheme
        self._host = parsed.hostname
        self._port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self._target = parsed.path or "/"
        if parsed.query:
            self._target += "?" + parsed.query
        self._conn = None
        self._verified = True

    @property
    def total(self):
        with self._lock:
            return self._total

    def _check_open(self):
        if self._closed:
            raise OSError("播放请求已取消")

    # --- connection lifecycle -------------------------------------------------
    def _build_connection(self, verified):
        # Mirror net's exact TLS context selection (verified, falling back to
        # unverified when no CA bundle exists, e.g. some CoreELEC images).
        context = _verified_context() if verified else _unverified_context()
        if self._scheme == "https":
            return http.client.HTTPSConnection(
                self._host, self._port, timeout=self.timeout, context=context)
        return http.client.HTTPConnection(
            self._host, self._port, timeout=self.timeout)

    def _connect(self):
        """Create a connection, downgrading TLS verification on cert failure."""
        try:
            return self._build_connection(self._verified)
        except (ssl.SSLError, OSError, RuntimeError, AttributeError, ValueError) as exc:
            if self._verified and _looks_like_cert_error(exc):
                self._verified = False
                try:
                    return self._build_connection(False)
                except Exception:
                    raise OSError("视频服务器连接失败或超时") from exc
            raise OSError("视频服务器连接失败或超时") from exc

    def _close_conn(self):
        conn = self._conn
        self._conn = None
        if conn is not None:
            with contextlib.suppress(Exception):
                conn.close()

    @staticmethod
    def _response_socket(response):
        sock = getattr(response, "sock", None)
        if sock is None:
            raw = getattr(getattr(response, "fp", None), "raw", None)
            sock = getattr(raw, "_sock", None)
        return sock

    @staticmethod
    def _shutdown_response(response):
        sock = RemoteVideo._response_socket(response)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    @staticmethod
    def _cancel_response(response):
        RemoteVideo._shutdown_response(response)
        try:
            response.close()
        except (OSError, ValueError):
            pass

    @staticmethod
    def _safe_cancel(response):
        if response is not None:
            RemoteVideo._cancel_response(response)

    # --- range reads -----------------------------------------------------------
    def _range(self, start, end):
        if start < 0 or end < start or end - start >= media_crypto.MAX_HEADER:
            raise ValueError("视频读取范围异常")
        with self._lock:
            self._check_open()
            validator = self._etag or self._modified
        headers = {
            "User-Agent": VIDEO_UA,
            "Referer": "https://novel.snssdk.com/",
            "Range": "bytes={}-{}".format(start, end),
            "Accept-Encoding": "identity",
            "Connection": "keep-alive",
        }
        if validator:
            headers["If-Range"] = validator
        deadline = time.monotonic() + self.timeout

        with self._conn_lock:
            for attempt in (0, 1):
                with self._lock:
                    self._check_open()
                conn = self._conn
                if conn is None:
                    conn = self._connect()
                    self._conn = conn
                # A reused socket may have been left with a tiny deadline
                # timeout from the previous chunk's read loop; restore it.
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    sock.settimeout(self.timeout)
                response = None
                try:
                    conn.request("GET", self._target, headers=headers)
                    response = conn.getresponse()
                    with self._lock:
                        self._check_open()
                    if response.getcode() != 206:
                        raise OSError("视频服务器不支持分段读取（HTTP {}）".format(response.getcode()))
                    match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", "").strip())
                    if match is None:
                        raise OSError("视频分段响应格式异常")
                    begin, finish, full = map(int, match.groups())
                    last = min(end, full - 1)
                    if (full <= 0 or full > media_crypto.MAX_OFFSET or begin != start
                            or finish != last or last < start):
                        raise OSError("视频分段范围不匹配")
                    expected = last - start + 1
                    content_length = response.headers.get("Content-Length")
                    if content_length is not None:
                        if not content_length.isdigit() or int(content_length) != expected:
                            raise OSError("视频分段长度不匹配")
                    if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
                        raise OSError("视频服务器返回了不支持的压缩分段")
                    etag = response.headers.get("ETag")
                    if etag and etag.startswith("W/"):
                        etag = None
                    modified = response.headers.get("Last-Modified")
                    with self._lock:
                        self._check_open()
                        if ((self._total and self._total != full)
                                or (self._etag and etag and self._etag != etag)
                                or (not self._etag and self._modified and modified
                                    and self._modified != modified)):
                            raise OSError("视频资源已变化，请重新播放")
                    # One extra byte detects an overlong chunked response, while
                    # bounding memory even if a server lies about Content-Range.
                    raw = bytearray()
                    reader = getattr(response, "read1", response.read)
                    self._responses.add(response)
                    try:
                        while len(raw) <= expected:
                            with self._lock:
                                self._check_open()
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                raise TimeoutError("range response deadline exceeded")
                            rsock = self._response_socket(response)
                            if rsock is not None:
                                rsock.settimeout(remaining)
                            piece = reader(min(64 * 1024, expected + 1 - len(raw)))
                            if not piece:
                                break
                            raw.extend(piece)
                    finally:
                        self._responses.discard(response)
                    with self._lock:
                        self._check_open()
                    if len(raw) != expected:
                        raise OSError("视频分段数据不完整或长度异常")
                    with self._lock:
                        self._check_open()
                        if self._total and self._total != full:
                            raise OSError("视频资源已变化，请重新播放")
                        if self._etag is None:
                            self._etag = etag
                        if self._modified is None:
                            self._modified = modified
                    if response.will_close:
                        # Server asked to close; do not reuse this socket.
                        self._close_conn()
                    return bytes(raw), full
                except TimeoutError:
                    self._safe_cancel(response)
                    self._close_conn()
                    raise
                except ssl.SSLError as exc:
                    self._safe_cancel(response)
                    self._close_conn()
                    if attempt == 0 and self._verified and _looks_like_cert_error(exc):
                        self._verified = False
                        continue
                    raise OSError("视频服务器连接失败或超时") from exc
                except (http.client.HTTPException, OSError) as exc:
                    self._safe_cancel(response)
                    self._close_conn()
                    if attempt == 0 and isinstance(exc, _RECONNECTABLE):
                        # Idle keep-alive socket dropped by the peer: reconnect
                        # once and retry transparently.
                        continue
                    raise OSError("视频服务器连接失败或超时") from exc

    def prepare(self):
        with self._prepare_lock:
            with self._lock:
                self._check_open()
                if self._prepared is not None:
                    return self
            first, full = self._range(0, PROBE_SIZE - 1)
            with self._lock:
                self._check_open()
                self._total = full
            prefix = first
            if self.key is None:
                # A plain MP4 may put moov after mdat; it needs no index rewrite.
                if len(first) < 12 or first[4:8] != b"ftyp":
                    raise OSError("不支持的视频容器")
                prepared = media_crypto.Prepared(b"", ())
            else:
                end = media_crypto.header_end(first, full)
                if end > len(first):
                    extra, _ = self._range(len(first), end - 1)
                    header = first + extra
                    prefix = header[:MAX_READ]
                else:
                    header = first[:end]
                prepared = media_crypto.prepare(header, self.key)
                if any(sample.end > full or sample.start < end for sample in prepared.samples):
                    raise OSError("视频样本超出有效媒体范围")
            with self._lock:
                self._check_open()
                self._prefix = prefix
                self._prepared = prepared
            return self

    def warm(self):
        """Optionally retain up to 1 MiB of raw prefix, never a whole episode."""
        with self._prepare_lock:
            self.prepare()
            with self._lock:
                self._check_open()
                prefix = self._prefix
                end = min(self._total, MAX_READ)
            if len(prefix) < end:
                extra, _ = self._range(len(prefix), end - 1)
                with self._lock:
                    self._check_open()
                    self._prefix = prefix + extra
            return self

    def read(self, start, length):
        if (not isinstance(start, int) or not isinstance(length, int) or start < 0
                or not 1 <= length <= MAX_READ):
            raise ValueError("每次视频读取长度必须在 1 字节到 1 MiB 之间")
        self.prepare()
        with self._lock:
            self._check_open()
            total, cached, prepared = self._total, self._prefix, self._prepared
        if start >= total:
            return b""
        end = min(total, start + length)
        available = max(0, min(end, len(cached)) - start)
        first = cached[start:start + available] if available else b""
        if start + available < end:
            extra, _ = self._range(start + available, end - 1)
            raw = first + extra
        else:
            raw = first
        result = media_crypto.decrypt(raw, start, self.key, prepared)
        with self._lock:
            self._check_open()
        return result

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            responses = tuple(self._responses)
            self._responses.clear()
            self._prefix = b""
            self._prepared = None
        for response in responses:
            # The reader owns response.close(); shutting the socket underneath it
            # makes any in-flight read raise so it unwinds and drops the conn.
            self._shutdown_response(response)
        self._close_conn()

    def __enter__(self):
        return self.prepare()

    def __exit__(self, *_):
        self.close()
