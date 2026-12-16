# -*- coding: utf-8 -*-
"""Range-capable relay for streams whose CDN refuses Range requests.

Why this exists
---------------
Douyu's CDN ignores (or refuses) HTTP Range, but Kodi's curl input layer always
asks for a range while probing and buffering a stream. The box's log shows the
consequence:

    CCurlFile::CReadState::FillBuffer - Failed: Failure when receiving data
                                       from the peer(56)
    CCurlFile::CReadState::FillBuffer - Failed: Requested range was not
                                       delivered by the server(33)
    CVideoPlayer::OnExit()

so Douyu playback dies within ~2s on the CoreELEC box while the other four
platforms (whose CDNs honour Range) play fine. `seekable=0` does not help: Kodi
still issues the range during its initial probe.

The fix is to put a tiny local HTTP server in between. It fetches the upstream
stream itself (which works -- a plain GET succeeds), buffers it, and answers
Kodi's range requests from that buffer. Kodi then sees a normal Range-capable
origin and playback proceeds.

The relay is deliberately minimal:
  * one listener on 127.0.0.1, started on demand and stopped when playback ends
  * upstream fetched once, streamed into an in-memory ring buffer
  * Range requests served from the buffer, with 206 + Content-Range
  * no writes outside the add-on profile, no persistent processes

Protocol with the add-on: the add-on rewrites the stream URL it hands Kodi to
point at http://127.0.0.1:<port>/<token>, and keeps the original URL and headers
so the relay can fetch it.
"""

import http.server
import os
import socketserver
import threading
import time
import urllib.request

try:
    import xbmc
except ImportError:  # pragma: no cover - unit tests import this without Kodi
    xbmc = None

# Upstream fetch timeout and how much to buffer.
FETCH_TIMEOUT = 30
BUFFER_LIMIT = 64 * 1024 * 1024


class _Buffer(object):
    """A growing byte buffer that a reader can Range over.

    Offsets are absolute positions in the upstream stream. When the buffer is
    trimmed to stay under `limit`, the base offset of what remains advances, so
    an offset that has been trimmed away is reported as unavailable rather than
    silently clamped (which would hand Kodi the wrong bytes and corrupt video).
    """

    def __init__(self, limit=BUFFER_LIMIT):
        self._chunks = []
        self._base = 0          # absolute offset of self._chunks[0][0]
        self._length = 0        # bytes currently held
        self._total = 0         # bytes ever appended (i.e. the stream length so far)
        self._lock = threading.Lock()
        self._done = threading.Event()
        self._limit = limit
        self.error = None

    def append(self, data):
        with self._lock:
            self._chunks.append(data)
            self._length += len(data)
            self._total += len(data)
            # Trim the oldest chunk when over the limit, advancing the base so
            # absolute offsets stay meaningful.
            while self._length > self._limit and len(self._chunks) > 1:
                drop = self._chunks.pop(0)
                self._length -= len(drop)
                self._base += len(drop)

    def finish(self, error=None):
        self.error = error
        self._done.set()

    @property
    def finished(self):
        return self._done.is_set()

    @property
    def start_offset(self):
        """The earliest absolute offset still buffered."""
        with self._lock:
            return self._base

    @property
    def end_offset(self):
        """One past the last absolute offset buffered."""
        with self._lock:
            return self._base + self._length

    @property
    def length(self):
        """Bytes buffered right now (what a fresh reader can be served)."""
        with self._lock:
            return self._length

    def read(self, start, end, timeout=None):
        """Return bytes for [start, end), or None if they are unavailable.

        Note the interval is HALF-OPEN: [start, end) -- exactly like HTTP's
        Content-Range "bytes a-b" where b is the last byte INCLUSIVE. Callers
        pass end = last_byte + 1, so a 100-byte stream is read(0, 100).

        Waits for the data to arrive when the stream is still open. Returns None
        when the requested range has been trimmed away (the reader asked for
        something we no longer hold) or when upstream ended before it arrived.

        The public accessors (start_offset/end_offset) take the lock themselves,
        so the internals are read directly here -- calling them while already
        holding the lock would deadlock, which is exactly how this used to hang.
        """
        deadline = None if timeout is None else time.time() + timeout
        while True:
            with self._lock:
                if start < self._base:
                    # Trimmed away; do not fabricate data.
                    return None
                if end <= self._base + self._length:
                    # Everything requested is already buffered.
                    offset = self._base
                    for index, chunk in enumerate(self._chunks):
                        chunk_end = offset + len(chunk)
                        if chunk_end <= start:
                            offset = chunk_end
                            continue
                        local = start - offset
                        available = b"".join(self._chunks[index:])
                        wanted = end - start
                        if local + wanted <= len(available):
                            return available[local:local + wanted]
                        break
                if self.finished:
                    return None
            if deadline is not None and time.time() >= deadline:
                return None
            time.sleep(0.05)


class _Fetcher(threading.Thread):
    """Pulls the upstream stream into the buffer."""

    daemon = True

    def __init__(self, buffer, url, headers):
        super().__init__()
        self.buffer = buffer
        self.url = url
        self.headers = headers or {}

    def run(self):
        request = urllib.request.Request(self.url)
        for key, value in self.headers.items():
            request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as resp:
                while True:
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    self.buffer.append(chunk)
            self.buffer.finish()
        except Exception as exc:  # noqa: BLE001 - report through the buffer
            self.buffer.finish(error=str(exc))


class RelayHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "SimpleLiveRelay/1.0"

    # Injected by the server factory.
    buffers = {}
    metas = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = self.path.lstrip("/").split("?")[0]
        buffer = self.buffers.get(path)
        meta = self.metas.get(path)
        if buffer is None or meta is None:
            self.send_error(404, "unknown stream")
            return

        # How Kodi consumes this matters more than the range it asks for.
        #
        # For a progressive live FLV, Kodi's curl layer opens ONE request and
        # then keeps reading bytes as they arrive, exactly like it would from the
        # CDN. If we answer a single bounded response and close, Kodi sees EOF
        # and stops playback within seconds even though upstream is still live
        # (that is precisely the 5-second exit we measured).
        #
        # So: honour the requested start offset, then STREAM -- write the
        # requested bytes and keep following the buffer as upstream appends, until
        # the client disconnects or upstream ends. Range semantics are preserved
        # for the initial offset, which is all Kodi's probe needs.
        start, end = 0, None
        range_header = self.headers.get("Range")
        if range_header and range_header.startswith("bytes="):
            spec = range_header[len("bytes="):].split(",", 1)[0]
            first, _, last = spec.partition("-")
            try:
                if first:
                    start = int(first)
                if last:
                    end = int(last) + 1
            except ValueError:
                start, end = 0, None

        # A HEAD-like probe or a fully bounded range: answer once and finish.
        if self.command == "HEAD" or end is not None:
            data = buffer.read(start, end if end is not None else start + 65536,
                               timeout=20)
            if data is None:
                self.send_response(416)
                self.send_header(
                    "Content-Range",
                    "bytes */{}".format(buffer.end_offset))
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(206 if range_header else 200)
            self.send_header("Content-Type",
                             meta.get("content_type", "video/x-flv"))
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Content-Range", "bytes {}-{}/{}".format(
                start, start + len(data) - 1,
                buffer.end_offset if buffer.finished else "*"))
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:  # noqa: BLE001
                pass
            return

        # Otherwise: stream. No Content-Length (chunked would also work, but Kodi
        # is happy with a bare 200 and a never-ending body for live FLV).
        self.send_response(200)
        self.send_header("Content-Type", meta.get("content_type", "video/x-flv"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        # Kodi's demuxer reads the first bytes to identify the stream. If the
        # first read blocks too long it gives up before the video thread is ever
        # created (symptom: "Creating Demuxer" and then nothing). So the first
        # write must happen as soon as ANY data is available, and only then may
        # we settle into a steady cadence.
        position = start
        idle = 0
        first_write = True
        try:
            while True:
                # Short timeout for the first read so the demuxer is never left
                # waiting on an empty buffer.
                data = buffer.read(position, position + 65536,
                                   timeout=0.5 if first_write else 5.0)
                if data is None:
                    if buffer.finished:
                        break
                    idle += 1
                    if idle > 240:
                        break
                    continue
                idle = 0
                first_write = False
                self.wfile.write(data)
                position += len(data)
        except Exception:  # noqa: BLE001 - client went away
            pass


class RelayServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    # A live FLV can be long-lived; do not let the socket time out mid-stream.
    timeout = None


class StreamRelay(object):
    """Starts a relay for one stream and returns the URL to hand to Kodi.

    A watchdog thread stops the relay once Kodi is no longer playing. Without it
    a relay whose playback ended would keep fetching upstream forever and leak a
    socket, which matters a lot on a TV box.
    """

    def __init__(self, url, headers=None, port=0, content_type="video/x-flv",
                 watch_playback=False):
        self.url = url
        self.headers = headers or {}
        self.buffer = _Buffer()
        self.token = os.urandom(8).hex()
        self.server = RelayServer(("127.0.0.1", port), RelayHandler)
        RelayHandler.buffers[self.token] = self.buffer
        RelayHandler.metas[self.token] = {"content_type": content_type}
        self.port = self.server.server_address[1]
        self._fetcher = _Fetcher(self.buffer, url, self.headers)
        self._fetcher.daemon = True
        self._thread = threading.Thread(target=self.server.serve_forever,
                                        daemon=True)
        self._thread.start()
        self._closed = False
        self._watchdog = None
        if watch_playback:
            self._start_watchdog()

    def _start_watchdog(self):
        """Stop the relay when Kodi stops playing."""
        def watch():
            # Give playback a moment to actually start before watching for the
            # end, so a slow start is not mistaken for "nothing playing".
            time.sleep(10)
            while not self._closed:
                try:
                    playing = xbmc.Player().isPlayingVideo()
                except Exception:  # noqa: BLE001 - xbmc may be unavailable
                    return
                if playing is False:
                    break
                time.sleep(2)
            self.close()

        self._watchdog = threading.Thread(target=watch, daemon=True)
        self._watchdog.start()

    @property
    def local_url(self):
        return "http://127.0.0.1:{}/{}".format(self.port, self.token)

    def prime(self, seconds=1.5):
        """Start the upstream fetch and let some data arrive."""
        self._fetcher.start()
        deadline = threading.Event()
        timer = threading.Timer(seconds, deadline.set)
        timer.daemon = True
        timer.start()
        deadline.wait(seconds)
        return self.buffer.length

    def close(self):
        # Idempotent: the watchdog and the player can both call this.
        if self._closed:
            return
        self._closed = True
        RelayHandler.buffers.pop(self.token, None)
        RelayHandler.metas.pop(self.token, None)
        try:
            self.server.shutdown()
            self.server.server_close()
        except Exception:  # noqa: BLE001
            pass


def start_relay(url, headers=None, content_type="video/x-flv", prime=1.5,
                watch_playback=True):
    """Convenience wrapper: start a relay and wait for initial data."""
    relay = StreamRelay(url, headers=headers, content_type=content_type,
                        watch_playback=watch_playback)
    buffered = relay.prime(prime)
    if buffered == 0:
        # Nothing arrived; the upstream is probably dead. Let the caller decide.
        relay.close()
        return None, 0
    return relay, buffered
