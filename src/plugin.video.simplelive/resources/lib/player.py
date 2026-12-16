# -*- coding: utf-8 -*-
"""Turn a resolved play URL into something Kodi will actually play.

Three things matter here:

1. **Anti-leech headers.** These CDNs reject requests without a matching
   Referer/User-Agent. Only bilibili and huya return headers from the sidecar;
   douyu, douyin and kuaishou return none, so this module supplies per-site
   defaults. Without them playback fails with a 403 or an instant EOF.

2. **Which inputstream to use.** Kodi plays HLS natively via ffmpeg, but for
   live HLS `inputstream.adaptive` gives timeshift/pause and proper live-edge
   handling. FLV has no special case in Kodi: it falls through to the curl
   inputstream and ffmpeg's flv demuxer, and `inputstream.adaptive` cannot
   handle it at all (it is a segmented-stream demuxer), so FLV must be left to
   the default player.

3. **Range support.** Kodi's curl layer always asks for a byte range while
   probing and buffering. Some CDNs refuse Range, and playback then dies after a
   couple of seconds with "Requested range was not delivered by the server".
   Those streams are routed through a small local relay (relay.py) that fetches
   upstream itself and answers Kodi's ranges from a buffer. See NEEDS_RELAY
   below for which platforms this applies to.

Header syntax, for the record (from Kodi's CUrlOptions::AddOptions):
  <url>|Header=Value&Header2=Value2
  - split on '&', the FIRST '=' delimits key from value
  - both key and value are URL-decoded, so values must be percent-encoded
  - `!Name=Value` forces a header Kodi does not know
"""

import os
import re
import urllib.parse

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin

# Used to launch the danmaku worker in its own invocation.
# Read from addon.xml instead of hardcoding: the per-platform variants
# (plugin.video.simplelive-arm64 / -arm32 / -win64) must resolve to their own id,
# otherwise the danmaku RunPlugin would call a plugin that is not installed.
_ADDON_ID = xbmcaddon.Addon().getAddonInfo('id')


def _quote(value):
    return urllib.parse.quote(str(value), safe='')


# Headers Kodi treats specially and passes through to curl/ffmpeg directly.
# Anything else is fine too; this list only matters for the URL pipe form.
_KNOWN_HEADERS = {'referer', 'user-agent', 'cookie', 'origin'}

# Per-site fallbacks, used when the sidecar returns no headers of its own.
# Kept in sync with what the Flutter app relies on.
_DEFAULT_UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
               '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36')

_SITE_DEFAULT_HEADERS = {
    'bilibili': {
        'referer': 'https://live.bilibili.com/',
        'user-agent': _DEFAULT_UA,
    },
    'douyu': {
        # The room id is appended by _headers_for().
        'referer': 'https://www.douyu.com/',
        'user-agent': _DEFAULT_UA,
    },
    'huya': {
        'user-agent': ('HYSDK(Windows, 30000002)_APP(pc_exe&7060000&official)'
                       '_SDK(trans&2.32.3.5646)'),
    },
    'douyin': {
        'referer': 'https://live.douyin.com/',
        'user-agent': _DEFAULT_UA,
    },
    'kuaishou': {
        'referer': 'https://live.kuaishou.com/',
        'user-agent': _DEFAULT_UA,
    },
}

# Sites whose CDN refuses HTTP Range requests.
#
# Kodi's curl input layer always issues a range while probing and buffering a
# stream, so on such a CDN playback dies within a couple of seconds with
# "Requested range was not delivered by the server". The CoreELEC box's log
# shows exactly that for Douyu. These streams are therefore played through a
# local relay that fetches upstream itself and answers Kodi's ranges from a
# buffer, so Kodi sees an ordinary Range-capable origin.
#
# The other four platforms honour Range and are played directly, so the relay is
# only paid for where it is needed.
NEEDS_RELAY = {'douyu'}

# The relay must stay alive for the whole playback, so it is kept in a module
# level variable rather than a local that could be garbage collected.
_ACTIVE_RELAY = None


def _headers_for(site_id, room_id, provided):
    """Merge sidecar-provided headers over per-site defaults."""
    headers = dict(_SITE_DEFAULT_HEADERS.get(site_id, {}))
    if site_id == 'douyu':
        headers['referer'] = 'https://www.douyu.com/{}'.format(room_id)
    for key, value in (provided or {}).items():
        if value:
            headers[key.lower()] = value
    return headers


def _classify(url):
    """Return 'hls', 'flv' or 'other' from the URL path."""
    path = url.split('?', 1)[0].lower()
    if path.endswith('.m3u8'):
        return 'hls'
    if path.endswith('.flv'):
        return 'flv'
    # Some CDNs hide the extension behind a redirect or query param.
    if '.m3u8' in url.lower():
        return 'hls'
    if '.flv' in url.lower():
        return 'flv'
    return 'other'


def build_pipe_url(url, headers):
    """Encode `url|Header=Value&...` exactly the way Kodi parses it."""
    if not headers:
        return url
    parts = []
    for key, value in headers.items():
        if not value:
            continue
        # Values are URL-decoded by Kodi, so encode anything structural.
        parts.append('{}={}'.format(
            urllib.parse.quote(str(key), safe=''),
            urllib.parse.quote(str(value), safe=''),
        ))
    if not parts:
        return url
    return '{}|{}'.format(url, '&'.join(parts))


def _ias_header_string(headers):
    """inputstream.adaptive uses the same &/=/percent-decoding convention."""
    return '&'.join(
        '{}={}'.format(k, urllib.parse.quote(str(v), safe=''))
        for k, v in headers.items() if v
    )


def build_item(site_id, room_id, room_title, quality_index=None, line_index=None):
    """Resolve a room and build a fully configured ListItem.

    Returns (item, error_message). Exactly one of the two is None. This is shared
    by both playback paths so header handling, inputstream selection and danmaku
    behave identically whether playback starts from a listing or from the grid
    window.
    """
    from resources.lib import sidecar

    try:
        data = sidecar.play_urls(site_id, room_id, quality_index)
    except sidecar.SidecarError as exc:
        return None, '解析失败：{}'.format(exc)

    urls = data.get('urls') or []
    if not urls:
        if not data.get('status', True):
            return None, '该直播间当前未开播。'
        return None, '没有解析到可播放的地址。'

    # Prefer the requested mirror line; fall back to the first. The upstream
    # ordering puts FLV/RTMP ahead of HLS for latency and we preserve it.
    if line_index is not None and 0 <= line_index < len(urls):
        url = urls[line_index]
    else:
        url = urls[0]
    headers = _headers_for(site_id, room_id, data.get('headers'))
    kind = _classify(url)

    title = data.get('title') or room_title or '直播'
    quality = data.get('quality') or ''

    # For CDNs that refuse Range requests, hand Kodi a local relay URL instead
    # of the CDN's. The relay fetches upstream itself and answers Kodi's ranges
    # from a buffer, so Kodi sees an ordinary Range-capable origin. Everything
    # else is played directly against the CDN.
    play_url = url
    if site_id in NEEDS_RELAY:
        relay, buffered = _start_relay(url, headers, kind)
        if relay is not None:
            play_url = relay.local_url
            xbmc.log('[simplelive] streaming {} through the local relay '
                     '({} bytes primed)'.format(site_id, buffered),
                     xbmc.LOGINFO)
        else:
            # No upstream data; fall back to the direct URL and let Kodi report
            # the failure rather than failing silently here.
            xbmc.log('[simplelive] relay primed 0 bytes for {}, using the '
                     'direct url'.format(site_id), xbmc.LOGWARNING)

    # A relay URL carries no header block: the relay owns the upstream headers.
    item = xbmcgui.ListItem(
        label=title, path=play_url if play_url != url else build_pipe_url(url, headers))
    # Stop Kodi from issuing its own content-type probe: the anti-leech headers
    # would not be applied to it and it often fails or 403s.
    item.setContentLookup(False)
    item.setInfo('video', {'title': title, 'plot': quality})

    # Danmaku, if enabled. Kodi has no 2D overlay API, so comments are rendered
    # as a rolling ASS subtitle track -- see danmaku.py for why that is the only
    # workable route and how the live-clock problem is handled.
    #
    # prepare() writes the (initially empty) file NOW, because Kodi ignores a
    # subtitle path that does not exist when playback starts. The comments are
    # then fed in by a SEPARATE invocation (danmaku_worker below): a thread here
    # would be killed the moment this plugin invocation returns, which is exactly
    # why the comments never appeared.
    try:
        from resources.lib import danmaku_service
        subtitle_path = danmaku_service.prepare(site_id, room_id)
        if subtitle_path:
            item.setSubtitles([subtitle_path])
            _start_danmaku_worker(site_id, room_id)
    except Exception as exc:  # never let danmaku break playback
        xbmc.log('[simplelive] danmaku start failed: {}'.format(exc),
                 xbmc.LOGWARNING)

    if kind == 'hls':
        # Live HLS: inputstream.adaptive adds timeshift and live-edge handling.
        item.setMimeType('application/vnd.apple.mpegurl')
        item.setProperty('inputstream', 'inputstream.adaptive')
        header_string = _ias_header_string(headers)
        # Both are needed: the manifest itself is usually Referer-protected too.
        item.setProperty('inputstream.adaptive.manifest_headers', header_string)
        item.setProperty('inputstream.adaptive.stream_headers', header_string)
        item.setProperty('inputstream.adaptive.manifest_type', 'hls')
    elif kind == 'flv':
        # Progressive FLV: leave the default player (curl + ffmpeg flv demuxer).
        # The pipe headers above are what carry Referer/UA here.
        item.setMimeType('video/x-flv')
    else:
        item.setMimeType('video/mp4')

    return item, None


def play(handle, site_id, room_id, room_title, quality_index=None, line_index=None):
    """Resolve and hand a stream to Kodi via setResolvedUrl.

    Used by the plugin's play action, where Kodi is blocked waiting on the
    handle. The grid window uses play_item() instead, because it has no handle.
    """
    item, error = build_item(site_id, room_id, room_title, quality_index,
                             line_index)
    if error:
        _fail(handle, error)
        return
    xbmcplugin.setResolvedUrl(handle, True, item)


def play_item(site_id, room_id, room_title, quality_index=None, line_index=None,
              use_builtin=False):
    """Resolve and start playback directly (for use from a GUI window).

    A modal add-on window has no plugin handle, so setResolvedUrl is not
    available. Two ways to start playback from a GUI context:

      * xbmc.Player().play(item, listitem) -- the ListItem goes in the SECOND
        argument. The first takes the URL (a std::string) or a playlist, so
        passing a ListItem there raises "Failed to convert to input type to
        either a std::string or a p.PlayList".
      * xbmc.executebuiltin('PlayMedia(...)') -- a builtin, which is more
        forgiving and is what Kodi's own docs suggest for scripts.

    `use_builtin` selects the latter; it is preferred when the caller is inside a
    modal window, because Player() construction there can interact oddly with the
    window's own message loop.
    """
    item, error = build_item(site_id, room_id, room_title, quality_index,
                             line_index)
    if error:
        _notify(error, error=True)
        return False

    if use_builtin:
        # PlayMedia takes the path (already including the |header=... block) and
        # the property block Kodi understands.
        path = item.getPath() or item.getfilename()
        properties = []
        for key, value in (item.properties or {}).items():
            if key in ('IsPlayable',):
                continue
            properties.append('"{}"="{}"'.format(key, value))
        command = 'PlayMedia("{}"{})'.format(
            path, ', ' + ', '.join(properties) if properties else '')
        xbmc.executebuiltin(command)
        return True

    try:
        xbmc.Player().play(item.getPath() or item.getfilename(), item)
        return True
    except Exception as exc:  # noqa: BLE001 - fall back to the builtin
        xbmc.log('[simplelive] Player().play failed ({}), using PlayMedia'.format(
            exc), xbmc.LOGWARNING)
        xbmc.executebuiltin('PlayMedia("{}")'.format(
            item.getPath() or item.getfilename()))
        return True


def _start_danmaku_worker(site_id, room_id):
    """Kick off the danmaku session in its own plugin invocation.

    RunPlugin returns immediately, so this does not hold up playback, and the
    worker gets the long-lived process it needs -- a thread in THIS invocation
    would die as soon as the plugin returns.
    """
    try:
        xbmc.executebuiltin(
            'RunPlugin(plugin://{}/?action=danmaku&site={}&room={})'.format(
                _ADDON_ID, _quote(site_id), _quote(room_id)))
    except Exception as exc:  # noqa: BLE001
        xbmc.log('[simplelive] could not start the danmaku worker: {}'.format(
            exc), xbmc.LOGWARNING)


def _notify(message, error=False):
    """Show a notification without touching a plugin handle."""
    xbmcgui.Dialog().notification(
        'Simple Live', message,
        xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO, 5000)


def _start_relay(url, headers, kind):
    """Start the local relay, stopping any previous one.

    Returns (relay, bytes_primed); relay is None when nothing could be fetched.
    """
    global _ACTIVE_RELAY
    _stop_relay()

    try:
        from resources.lib import relay as relay_mod
    except Exception as exc:  # noqa: BLE001 - relay is best effort
        xbmc.log('[simplelive] relay unavailable: {}'.format(exc),
                 xbmc.LOGWARNING)
        return None, 0

    content_type = ('application/vnd.apple.mpegurl' if kind == 'hls'
                    else 'video/x-flv' if kind == 'flv' else 'video/mp4')
    try:
        relay, buffered = relay_mod.start_relay(url, headers=headers,
                                                content_type=content_type)
    except Exception as exc:  # noqa: BLE001
        xbmc.log('[simplelive] relay start failed: {}'.format(exc),
                 xbmc.LOGWARNING)
        return None, 0

    _ACTIVE_RELAY = relay
    return relay, buffered


def _stop_relay():
    """Tear down the running relay, if any."""
    global _ACTIVE_RELAY
    if _ACTIVE_RELAY is None:
        return
    try:
        _ACTIVE_RELAY.close()
    except Exception:  # noqa: BLE001
        pass
    _ACTIVE_RELAY = None


def stop_relay():
    """Public entry point: call before starting new playback."""
    _stop_relay()


def _fail(handle, message):
    """Report a playback failure without leaving Kodi hanging."""
    _notify(message, error=True)
    xbmcplugin.setResolvedUrl(handle, False, xbmcgui.ListItem())
