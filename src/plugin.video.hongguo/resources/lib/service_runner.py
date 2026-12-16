# SPDX-License-Identifier: GPL-3.0-only
"""Kodi lifecycle adapter for the private loopback server and watch progress."""
import contextlib
import json
import os
import queue
import re
import signal
import threading
import time

import xbmc
import xbmcaddon
import xbmcvfs

from .client import Client
from .remote_video import RemoteVideo
from .proxy_runtime import (LocalServer, PlaybackRegistry, STATE_FILE, VERSION,
                            atomic_json, read_state, service_alive)
from .source_gate import Access, reset_session
from .sources import build_registry
from .storage import Store


class WatchTracker(xbmc.Player):
    def __init__(self, registry, store, url_prefix, logger, addon=None):
        super().__init__()
        self.registry = registry
        self.store = store
        self.url_prefix = url_prefix
        self.logger = logger
        self.addon = addon
        self.events = queue.Queue()
        self.event_lock = threading.Lock()
        self.event_session = None
        self.positions = {}
        self.current = None
        self.current_path = ''
        self.position = 0
        self.duration = 0
        self.last_write = 0

    # Player.SetViewMode only accepts the view-mode *string*; an integer is
    # rejected with InvalidParams, which executeJSONRPC does not raise.
    _FIT_MODES = {
        'normal': {'viewmode': 'normal', 'label': '完整显示'},
        'zoom': {'viewmode': 'stretchtofill', 'label': '填充全屏'},
        'stretch': {'viewmode': 'stretch16x9', 'label': '拉伸铺满'},
        'original': {'viewmode': 'original', 'label': '原始尺寸'},
    }

    def _read_fit_mode(self, vertical=False):
        mode = 'normal'
        if self.addon is not None:
            try:
                mode = (self.addon.getSetting('video_fit') or 'normal').lower()
            except Exception:
                mode = 'normal'
        if vertical:
            return self._FIT_MODES['normal']
        return self._FIT_MODES.get(mode, self._FIT_MODES['normal'])

    def _portrait_now(self):
        """Runtime portrait check on the video Kodi is actually rendering.

        The per-episode vertical flag travels with the detail payload, but a
        detail without the map (web fallback, or anything cached by an older
        release) used to make portrait dramas fall back to the user's stretch/
        zoom mode.  The aspect ratio of the playing video is authoritative, so
        it is re-read at every (re)application of the view mode; empty before
        the first frame, which the retry timers then cover.
        """
        try:
            value = float(xbmc.getInfoLabel('VideoPlayer.VideoAspect'))
        except (TypeError, ValueError):
            return False
        return 0.0 < value < 0.95

    def _apply_video_fit_now(self, vertical=False):
        if not vertical and self._portrait_now():
            vertical = True
        cfg = self._read_fit_mode(vertical)
        payload = {
            'jsonrpc': '2.0',
            'method': 'Player.SetViewMode',
            'params': {'viewmode': cfg['viewmode']},
            'id': 1,
        }
        try:
            response = json.loads(xbmc.executeJSONRPC(json.dumps(payload)) or '{}')
        except Exception as exc:
            self.logger('video_fit JSON-RPC failed: %s' % exc)
            return
        error = response.get('error') if isinstance(response, dict) else None
        if isinstance(error, dict):
            self.logger('video_fit rejected: %s' % error.get('message'))

    def _enforce_video_fit(self, vertical=False):
        """Apply the chosen display mode now and repeatedly after start.

        Kodi often (re)applies its own default view mode a moment after the
        video actually begins rendering, which would otherwise undo the setting
        we apply on playback start. Re-applying several times guarantees the
        portrait video stays in the chosen mode and survives auto-advance.
        """
        self._apply_video_fit_now(vertical)
        for delay in (0.5, 1.5, 3.0):
            timer = threading.Timer(delay, self._apply_video_fit_now, args=(vertical,))
            timer.daemon = True
            timer.start()

    def onPlayBackStarted(self):
        try:
            path = self.getPlayingFile()
        except RuntimeError:
            return
        if not path.startswith(self.url_prefix):
            return
        try:
            session = self.registry.playing(path)
        except Exception:
            session = None
        self._enforce_video_fit(bool((session.meta or {}).get('vertical')) if session else False)

    def onPlayBackEnded(self):
        self._terminal('ended')

    def onPlayBackStopped(self):
        self._terminal('stopped')

    def onPlayBackError(self):
        self._terminal('error')

    def onAVStarted(self):
        # Bind callbacks to a concrete stream. The polling thread may observe B
        # before Kodi dispatches A's delayed ended callback.
        try:
            path = self.getPlayingFile()
            session = self.registry.playing(path) if path.startswith(self.url_prefix) else None
        except (RuntimeError, ValueError):
            session = None
        with self.event_lock:
            self.event_session = session
            self.current_path = path if path.startswith(self.url_prefix) else ''
        if session is not None:
            self._enforce_video_fit(bool((session.meta or {}).get('vertical')))

    def _terminal(self, kind):
        with self.event_lock:
            session = self.event_session
            self.event_session = None
            path = self.current_path
            self.current_path = ''
        if session is not None:
            # Free the playback session's memory immediately on stop/end/error so
            # low-RAM TV boxes never accumulate cached sessions between episodes.
            if path and path.startswith(self.url_prefix):
                try:
                    self.registry.release(path)
                except Exception as exc:
                    self.logger('release failed: %s' % exc)
        self.events.put((kind, session))

    def flush(self, completed=False, target=None):
        target = target or self.current
        sample = (target, self.position, self.duration) if target is self.current else self.positions.get(id(target))
        if target is not None and sample and sample[2] > 0:
            try:
                self.store.save_progress(target.meta, sample[1], sample[2], completed)
            except Exception as error:
                self.logger('progress write failed: ' + type(error).__name__)
        self.last_write = time.monotonic()

    def tick(self):
        while True:
            try:
                event, session = self.events.get_nowait()
            except queue.Empty:
                break
            if session is not None:
                self.flush(completed=event == 'ended', target=session)
                if session is self.current:
                    self.current = None
                elif self.current is not None:
                    # A late A event must not make A newer than actively playing B.
                    self.flush()
        try:
            if not self.isPlayingVideo():
                if self.current is not None:
                    self.flush()
                    self.current = None
                return
            path = self.getPlayingFile()
            if not path.startswith(self.url_prefix):
                if self.current is not None:
                    self.flush()
                    self.current = None
                return
            session = self.registry.playing(path)
            if session is None:
                return
            position, duration = self.getTime(), self.getTotalTime()
            if duration <= 0:
                return
            if session is not self.current:
                self.flush()
                self.current = session
                self.last_write = 0
            self.position, self.duration = position, duration
            self.positions[id(session)] = (session, position, duration)
            while len(self.positions) > 8:
                del self.positions[next(iter(self.positions))]
            with self.event_lock:
                if self.event_session is None:
                    self.event_session = session
            if time.monotonic() - self.last_write >= 10:
                self.flush()
        except RuntimeError:
            # The player can change state between isPlayingVideo and getTime.
            return


def run():
    addon = xbmcaddon.Addon('plugin.video.hongguo')
    profile = xbmcvfs.translatePath(addon.getAddonInfo('profile'))
    os.makedirs(profile, exist_ok=True)
    state = read_state(profile)
    if state and re.fullmatch(r'http://127\.0\.0\.1:[0-9]{1,5}', state.get('base', '')) \
            and re.fullmatch(r'[0-9a-f]{64}', state.get('token', '')):
        # A service claims to be alive. Reuse it only when it actually answers
        # and runs the same add-on version; otherwise take it over. A stale
        # state file whose process already died must never stop us starting.
        if state.get('version') == VERSION and service_alive(profile):
            return
        pid = state.get('pid')
        if pid and pid != os.getpid():
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        with contextlib.suppress(OSError):
            os.remove(os.path.join(profile, STATE_FILE))
        time.sleep(0.3)

    def log(message):
        level = xbmc.LOGINFO if addon.getSetting('debug') == 'true' else xbmc.LOGDEBUG
        xbmc.log('[plugin.video.hongguo] ' + message, level)

    server = None
    # A new playback service means a new Kodi run: rotate the session token so
    # any station unlock recorded by the previous run stops matching and the
    # hidden stations hide themselves again.
    reset_session(profile)
    access = Access(profile, logger=log)
    source_registry = build_registry(timeout=addon.getSetting('timeout') or 20, logger=log,
                                     access=access)
    registry = PlaybackRegistry(Client, RemoteVideo, log, source_registry=source_registry)
    tracker = None
    try:
        server = LocalServer(registry)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': .25}, daemon=True)
        thread.start()
        atomic_json(os.path.join(profile, STATE_FILE), server.state())
        tracker = WatchTracker(registry, Store(profile), server.base + '/' + server.token + '/media/', log, addon)
        monitor = xbmc.Monitor()
        while not monitor.waitForAbort(1):
            tracker.tick()
            registry.expire()
    except Exception as error:
        xbmc.log('[plugin.video.hongguo] service failed: ' + type(error).__name__, xbmc.LOGERROR)
    finally:
        if tracker is not None:
            tracker.flush()
        registry.close()
        if server is not None:
            server.shutdown()
            server.server_close()
            state = read_state(profile)
            if state and state.get('token') == server.token:
                with contextlib.suppress(OSError):
                    os.remove(os.path.join(profile, STATE_FILE))
