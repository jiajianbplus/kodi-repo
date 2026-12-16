# -*- coding: utf-8 -*-
"""Playback-time danmaku service.

Kodi add-ons cannot overlay graphics on the video plane, so bullet comments are
rendered as a rolling ASS subtitle track (see danmaku.py for that reasoning).

Process model -- why this is NOT a background thread
---------------------------------------------------
The service originally ran as a thread started from the playback code. That never
survived: Kodi ends a plugin invocation as soon as it returns, which kills the
whole Python process and the thread with it. Comments therefore appeared for a
second or two at most, and usually not at all.

The working shape is a two-step handoff, the same one the poster wall uses:

  1. `prepare()` runs SYNCHRONOUSLY in the playback invocation. It writes an
     initial (comment-free) ASS file and returns its path, so the ListItem can
     point at a subtitle file that already exists when playback starts -- Kodi
     ignores a subtitle path that does not exist yet.
  2. `run_blocking()` runs in a DEDICATED plugin invocation (`?action=danmaku`).
     It owns the sidecar subprocess and rewrites the ASS file until playback
     stops. Only a purpose-made invocation may block for minutes.

Because step 2 is a different process, it cannot be told "stop" by the player
directly; it watches playback state and a marker file instead.
"""

import os
import subprocess
import threading
import time

import xbmc

from resources.lib import danmaku as danmaku_mod
from resources.lib import sidecar

# How often the ASS file is rewritten. Lower feels more live but costs I/O.
REFRESH_SECONDS = 1.5

# Give up if the sidecar produces nothing at all for this long.
IDLE_TIMEOUT = 45.0

# Stop early once playback has been gone this long, so a finished session does not
# leave a stray process behind when the player exits between checks.
PLAYBACK_GONE_LIMIT = 6


def _danmaku_dir():
    path = os.path.join(sidecar.profile_path(), 'danmaku')
    if not os.path.isdir(path):
        try:
            os.makedirs(path)
        except OSError:
            pass
    return path


def subtitle_path():
    return os.path.join(_danmaku_dir(), 'live.ass')


def _stop_marker():
    """Marker file used to tell a running session to exit.

    Written by the playback invocation when it starts or stops; a session that
    sees it newer than its own start time exits. A file is used because the
    session runs in a different process from the player.
    """
    return os.path.join(_danmaku_dir(), 'stop')


def _enabled():
    try:
        import xbmcaddon
        return xbmcaddon.Addon().getSetting('danmaku_enabled') != 'false'
    except Exception:  # noqa: BLE001
        return True


def _refresh_interval():
    try:
        import xbmcaddon
        value = xbmcaddon.Addon().getSetting('danmaku_refresh')
        if value:
            return max(0.5, min(5.0, float(value)))
    except Exception:  # noqa: BLE001
        pass
    return REFRESH_SECONDS


def prepare(site_id, room_id):
    """Create the subtitle file so playback can reference it immediately.

    Returns the path, or None when danmaku is off or the file cannot be written.
    Also clears any stop marker so a session started now is not immediately
    cancelled by a marker left by the previous one.
    """
    if not _enabled():
        return None
    path = subtitle_path()
    try:
        marker = _stop_marker()
        if os.path.exists(marker):
            os.remove(marker)
    except OSError:
        pass
    try:
        # An empty-but-valid ASS file: Kodi accepts the track and shows nothing
        # until the first comments arrive.
        track = danmaku_mod.DanmakuTrack(path)
        track.write()
    except Exception as exc:  # noqa: BLE001 - never block playback
        xbmc.log('[simplelive] danmaku prepare failed: {}'.format(exc),
                 xbmc.LOGWARNING)
        return None
    return path


def request_stop():
    """Ask any running session to exit (called when playback ends)."""
    try:
        with open(_stop_marker(), 'w', encoding='utf-8') as handle:
            handle.write(str(time.time()))
    except OSError:
        pass


def run_blocking(site_id, room_id):
    """Stream comments into the ASS file until playback ends. Blocks.

    Called from a dedicated `?action=danmaku` invocation, because a plugin
    invocation that returns is torn down along with anything it started.
    """
    if not _enabled():
        return

    binary = sidecar.sidecar_path()
    if not binary:
        xbmc.log('[simplelive] danmaku: sidecar binary missing', xbmc.LOGWARNING)
        return

    path = subtitle_path()
    track = danmaku_mod.DanmakuTrack(path)
    refresh = _refresh_interval()

    cmd = [binary, 'danmaku', site_id, str(room_id)]
    config = sidecar._write_config()
    if config:
        cmd += ['--config', config]

    env = os.environ.copy()
    bin_dir = os.path.dirname(binary)
    env['PATH'] = bin_dir + os.pathsep + env.get('PATH', '')

    popen_kwargs = {
        # Binary mode with bufsize=0: line buffering is not supported in binary
        # mode and only produced a warning, but the reader below is line-based, so
        # the buffer must not hold data back.
        'stdout': subprocess.PIPE,
        'stderr': subprocess.DEVNULL,
        'stdin': subprocess.DEVNULL,
        'env': env,
        'cwd': bin_dir,
        'bufsize': 0,
    }
    if os.name == 'nt':
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = subprocess.SW_HIDE
            popen_kwargs['startupinfo'] = si
        except Exception:  # noqa: BLE001
            pass
        popen_kwargs['creationflags'] = getattr(
            subprocess, 'CREATE_NO_WINDOW', 0x08000000)

    try:
        process = subprocess.Popen(cmd, **popen_kwargs)
    except OSError as exc:
        xbmc.log('[simplelive] danmaku: cannot start sidecar: {}'.format(exc),
                 xbmc.LOGWARNING)
        return

    state = {'received': 0, 'last_line': time.time(), 'error': None,
             'stop': False}

    def read_loop():
        stream = process.stdout
        import json
        while not state['stop']:
            try:
                raw = stream.readline()
            except Exception:  # noqa: BLE001
                break
            if not raw:
                break
            state['last_line'] = time.time()
            line = raw.decode('utf-8', 'replace').strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue
            kind = message.get('type')
            if kind == 'error':
                state['error'] = message.get('message')
                continue
            if kind in ('started', 'ready', 'closed'):
                continue
            if track.add(message):
                state['received'] += 1

    reader = threading.Thread(target=read_loop)
    reader.daemon = True
    reader.start()

    marker = _stop_marker()
    started = time.time()
    gone = 0
    try:
        while True:
            # Exiting conditions: playback finished, a stop was requested, or
            # nothing ever arrived.
            if xbmc.Player().isPlayingVideo():
                gone = 0
            else:
                gone += 1
                if state['received'] > 0 or gone >= PLAYBACK_GONE_LIMIT:
                    break
            try:
                if os.path.exists(marker) and \
                        os.path.getmtime(marker) >= started:
                    break
            except OSError:
                pass
            if state['received'] == 0 and \
                    time.time() - state['last_line'] > IDLE_TIMEOUT:
                xbmc.log('[simplelive] danmaku: nothing received, stopping',
                         xbmc.LOGWARNING)
                break
            if track.should_write(refresh):
                track.write()
            xbmc.sleep(250)
    finally:
        state['stop'] = True
        try:
            process.kill()
        except Exception:  # noqa: BLE001
            pass
        track.close()
        xbmc.log('[simplelive] danmaku session ended ({} comments)'.format(
            state['received']), xbmc.LOGINFO)


def stop():
    """Backwards-compatible alias: ask the running session to exit."""
    request_stop()
