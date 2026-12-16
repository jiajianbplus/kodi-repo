# -*- coding: utf-8 -*-
"""Plugin entry point and router for plugin.video.simplelive.

Kodi calls this file for every navigation step with:
  sys.argv[1] = plugin handle
  sys.argv[2] = the base plugin URL

Navigation is encoded in the query string of the plugin URL, e.g.
  plugin://plugin.video.simplelive/?action=rooms&site=bilibili&sub=1
Playable leaves are marked IsPlayable and answered with setResolvedUrl.
"""

import os
import sys
import urllib.parse

import xbmc
import xbmcgui
import xbmcplugin
import xbmcaddon

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')

# Make `resources.lib.*` importable regardless of how Kodi sets up sys.path.
_ADDON_DIR = os.path.dirname(os.path.abspath(__file__))
if _ADDON_DIR not in sys.path:
    sys.path.insert(0, _ADDON_DIR)

# The plugin:// base URL the add-on is invoked as. Kodi passes it as argv[0], but
# the grid fallbacks below need it at call time, so derive it from the add-on id.
_PLUGIN_BASE = 'plugin://{}/'.format(ADDON.getAddonInfo('id'))

from resources.lib import sidecar  # noqa: E402
from resources.lib import player  # noqa: E402

SITE_NAMES = {
    'bilibili': '哔哩哔哩',
    'douyu': '斗鱼',
    'huya': '虎牙',
    'douyin': '抖音',
    'kuaishou': '快手',
}
SITE_ORDER = ['douyu', 'bilibili', 'huya', 'douyin', 'kuaishou']

PAGE_SIZE_HINT = 30


def _notify(message, error=False):
    xbmcgui.Dialog().notification(
        'Simple Live', message,
        xbmcgui.NOTIFICATION_ERROR if error else xbmcgui.NOTIFICATION_INFO,
        5000)


def _build_url(base, **params):
    clean = {k: v for k, v in params.items() if v is not None}
    return '{}?{}'.format(base, urllib.parse.urlencode(clean))


def _add_folder(base, label, params, art=None, plot=None):
    url = _build_url(base, **params)
    item = xbmcgui.ListItem(label=label)
    if art:
        item.setArt(art)
    if plot:
        item.setInfo('video', {'plot': plot})
    xbmcplugin.addDirectoryItem(_HANDLE, url, item, isFolder=True)


def _add_playable(base, label, params, art=None, plot=None, online=None):
    url = _build_url(base, **params)
    item = xbmcgui.ListItem(label=label)
    item.setProperty('IsPlayable', 'true')
    info = {'title': label}
    if plot:
        info['plot'] = plot
    if online is not None:
        info['playcount'] = 0
        info['count'] = online
    item.setInfo('video', info)
    if art:
        item.setArt(art)
    xbmcplugin.addDirectoryItem(_HANDLE, url, item, isFolder=False)


def _add_room(base, room, site_id, params):
    """Add a live room as a playable entry.

    Rooms route through the quality picker rather than playing immediately, so
    the user can pick 原画/蓝光/线路 instead of silently getting one stream.
    """
    label = _room_label(room)
    url = _build_url(base, **params)
    item = xbmcgui.ListItem(label=label)
    item.setProperty('IsPlayable', 'true')
    info = {
        'title': room.get('title') or label,
        'plot': '{}\n主播：{}\n人气：{}'.format(
            room.get('title') or '', room.get('userName') or '未知',
            _human(room.get('online') or 0)),
    }
    item.setInfo('video', info)
    art = _art(room.get('cover'))
    if art:
        item.setArt(art)
    xbmcplugin.addDirectoryItem(_HANDLE, url, item, isFolder=False)


def _room_label(room):
    title = room.get('title') or '未命名直播间'
    user = room.get('userName') or ''
    online = room.get('online') or 0
    bits = [title]
    if user:
        bits.append(user)
    if online:
        bits.append('人气 {}'.format(_human(online)))
    return ' | '.join(bits)


def _human(number):
    try:
        number = int(number)
    except (TypeError, ValueError):
        return str(number)
    if number >= 100000000:
        return '{:.1f}亿'.format(number / 100000000.0)
    if number >= 10000:
        return '{:.1f}万'.format(number / 10000.0)
    return str(number)


def _art(cover):
    if not cover:
        return None
    return {'thumb': cover, 'icon': cover, 'fanart': cover}


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def view_root(base):
    """Top level: the poster wall, with a list fallback.

    CRITICAL: a plug-in invocation must RETURN. `xbmcgui.WindowXML.doModal()`
    blocks forever, and Kodi's directory listing is waiting for this script to
    finish, so calling doModal() right here freezes the GUI on a spinner.

    The fix is the two-step handoff:
      1. answer the listing now, so Kodi's call returns immediately
         (`endOfDirectory(succeeded=False)` tells it not to render the empty
         listing), and
      2. open the window from a SEPARATE plug-in invocation via RunPlugin,
         which nobody is waiting on, so its doModal() can block harmlessly.

    That separate invocation is served by the `opengrid` action below.

    If the GUI API is unavailable, or the user turned the wall off, fall back to
    the plain list so the add-on always works.
    """
    use_grid = True
    try:
        use_grid = ADDON.getSetting('use_grid_home') != 'false'
    except Exception:
        pass

    if use_grid:
        # End the listing FIRST: Kodi must be released before anything modal.
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        # Then open the wall in its own invocation.
        xbmc.executebuiltin(
            'RunPlugin(plugin://plugin.video.simplelive/?action=opengrid)')
        return

    view_root_list(base)


def view_open_grid():
    """Serve the poster wall in a dedicated plug-in invocation.

    This runs via RunPlugin, so nothing is waiting on it and doModal() blocking is
    fine. That is exactly why the root action delegates here instead of opening
    the window itself.
    """
    try:
        from resources.lib import grid
        grid.open_grid(_ADDON_DIR)
    except Exception as exc:
        xbmc.log('[simplelive] grid window failed: {}'.format(exc),
                 xbmc.LOGERROR)
        xbmcgui.Dialog().notification(
            'Simple Live', '界面加载失败，请改用设置里关闭海报墙',
            xbmcgui.NOTIFICATION_ERROR, 6000)


def view_open_categories(site_id):
    """Open the category tree as a poster wall (keeps the poster UI)."""
    try:
        from resources.lib import grid
        grid.open_grid(_ADDON_DIR, mode=grid.GridController.MODE_CATEGORIES,
                       site_id=site_id)
    except Exception as exc:
        xbmc.log('[simplelive] category grid failed: {}'.format(exc),
                 xbmc.LOGWARNING)
        # Fall back to the plain listing so the user is never stranded.
        view_categories(_PLUGIN_BASE, site_id)


def view_open_rooms(site_id, sub_id, parent_id=None):
    """Open one category's rooms as a poster wall."""
    try:
        from resources.lib import grid
        grid.open_grid(_ADDON_DIR, mode=grid.GridController.MODE_ROOMS,
                       site_id=site_id, sub_id=sub_id, parent_id=parent_id)
    except Exception as exc:
        xbmc.log('[simplelive] rooms grid failed: {}'.format(exc),
                 xbmc.LOGWARNING)
        view_rooms(_PLUGIN_BASE, site_id, sub_id, sub_id, '', 1)


def view_root_list(base):
    """Plain list home (also the fallback when the poster wall is unavailable)."""
    for site_id in SITE_ORDER:
        _add_folder(base, SITE_NAMES[site_id], {'action': 'site', 'site': site_id})
    _add_folder(base, '搜索', {'action': 'search_menu'})
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_HANDLE)


def view_site(base, site_id):
    """Per-platform menu."""
    _add_folder(base, '热门直播', {'action': 'hot', 'site': site_id})
    _add_folder(base, '分类', {'action': 'categories', 'site': site_id})
    _add_folder(base, '搜索', {'action': 'search', 'site': site_id})
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


def view_hot(base, site_id, page=1):
    try:
        rooms = sidecar.recommend(site_id, page)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    for room in rooms:
        _add_room(
            base, room, site_id,
            {'action': 'quality', 'site': site_id, 'room': room.get('roomId'),
             'title': room.get('title') or ''},
        )

    if len(rooms) >= PAGE_SIZE_HINT:
        _add_folder(base, '下一页 ▶', {'action': 'hot', 'site': site_id,
                                       'page': page + 1})
    xbmcplugin.setContent(_HANDLE, 'videos')
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_LABEL)
    xbmcplugin.endOfDirectory(_HANDLE)


def view_categories(base, site_id):
    try:
        categories = sidecar.categories(site_id)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    for category in categories:
        children = category.get('children') or []
        if not children:
            # Some platforms expose flat categories; treat the node itself as
            # the selectable subcategory.
            _add_folder(
                base, category.get('name') or '未命名',
                {'action': 'rooms', 'site': site_id, 'sub': category.get('id'),
                 'parent': category.get('id'), 'name': category.get('name') or ''},
                art=_art(category.get('pic')),
            )
            continue
        # Group node: only a container, its children carry the real ids.
        _add_folder(
            base, '[{}]'.format(category.get('name') or '未命名'),
            {'action': 'subcategories', 'site': site_id, 'parent': category.get('id'),
             'name': category.get('name') or ''},
            art=_art(category.get('pic')),
        )
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


def view_subcategories(base, site_id, parent_id, parent_name):
    try:
        categories = sidecar.categories(site_id)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    found = None
    for category in categories:
        if str(category.get('id')) == str(parent_id):
            found = category
            break

    if not found:
        _notify('未找到该分类', error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    for sub in found.get('children') or []:
        _add_folder(
            base, sub.get('name') or '未命名',
            {'action': 'rooms', 'site': site_id, 'sub': sub.get('id'),
             'parent': parent_id, 'name': sub.get('name') or ''},
            art=_art(sub.get('pic')),
        )
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


def view_rooms(base, site_id, sub_id, parent_id, name, page=1):
    try:
        # parent_id must be forwarded: Kuaishou requires it to choose its endpoint.
        rooms = sidecar.category_rooms(site_id, sub_id, page,
                                       parent_id=parent_id)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    for room in rooms:
        _add_playable(
            base, _room_label(room),
            {'action': 'play', 'site': site_id, 'room': room.get('roomId'),
             'title': room.get('title') or ''},
            art=_art(room.get('cover')),
            plot=room.get('title'),
            online=room.get('online'),
        )

    if len(rooms) >= PAGE_SIZE_HINT:
        _add_folder(base, '下一页 ▶',
                    {'action': 'rooms', 'site': site_id, 'sub': sub_id,
                     'parent': parent_id, 'name': name, 'page': page + 1})
    xbmcplugin.setContent(_HANDLE, 'videos')
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_HANDLE)


def view_search_menu(base):
    for site_id in SITE_ORDER:
        _add_folder(base, SITE_NAMES[site_id], {'action': 'search', 'site': site_id})
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


def view_search(base, site_id, keyword=None):
    if not keyword:
        keyword = xbmcgui.Dialog().input('搜索 {}'.format(SITE_NAMES.get(site_id, '')),
                                         type=xbmcgui.INPUT_ALPHANUM)
    if not keyword or not keyword.strip():
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return
    keyword = keyword.strip()

    try:
        rooms = sidecar.search(site_id, keyword)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    if not rooms:
        _notify('没有搜索到直播间')

    for room in rooms:
        _add_playable(
            base, _room_label(room),
            {'action': 'play', 'site': site_id, 'room': room.get('roomId'),
             'title': room.get('title') or ''},
            art=_art(room.get('cover')),
            plot=room.get('title'),
            online=room.get('online'),
        )
    xbmcplugin.setContent(_HANDLE, 'videos')
    xbmcplugin.addSortMethod(_HANDLE, xbmcplugin.SORT_METHOD_UNSORTED)
    xbmcplugin.endOfDirectory(_HANDLE)


def view_quality_picker(base, site_id, room_id, title):
    """Quality + line picker.

    The sidecar returns one entry per quality, and each quality resolves to
    several URLs (mirror lines). We show quality first because that is what
    users care about, and expose the lines underneath so a broken CDN node can
    be worked around without leaving the room.

    The list comes from RESOLVED tiers, so tiers that map to the same stream are
    collapsed: Douyu labels 原画2K60 / 蓝光8M / 蓝光4M but serves one 4000 kbps
    stream for all three, and listing them separately implies a choice that does
    not exist.
    """
    try:
        resolved = sidecar.tiers(site_id, room_id)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    if not resolved:
        _notify('该直播间当前未开播或没有可用清晰度', error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    unique, seen = [], {}
    for option in resolved:
        stream = option.get('streamId') or ''
        if stream and stream in seen:
            seen[stream].append(option.get('quality'))
            continue
        entry = dict(option)
        entry['_aliases'] = []
        if stream:
            seen[stream] = entry['_aliases']
        unique.append(entry)

    # "Auto" resolves server-side to the first (highest) quality.
    _add_playable(base, '▶ 自动（最高画质）',
                  {'action': 'play', 'site': site_id, 'room': room_id,
                   'title': title})
    for option in unique:
        name = option.get('quality') or '未知'
        bitrate = option.get('bitrate')
        if bitrate:
            name = '{} · {}kbps'.format(name, bitrate)
        aliases = option.get('_aliases') or []
        if aliases:
            name = '{}（同 {}）'.format(name, '/'.join(str(a) for a in aliases))
        _add_folder(
            base, '{}  ▶'.format(name),
            {'action': 'lines', 'site': site_id, 'room': room_id,
             'title': title, 'quality': option.get('index'),
             'qname': option.get('quality') or ''},
        )
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


def view_lines(base, site_id, room_id, title, quality_index, quality_name):
    """List the mirror lines available for one quality."""
    try:
        data = sidecar.play_urls(site_id, room_id, quality_index)
    except sidecar.SidecarError as exc:
        _notify(str(exc), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    urls = data.get('urls') or []
    if not urls:
        _notify('该清晰度没有可用线路', error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
        return

    for index, url in enumerate(urls):
        proto = 'HLS' if '.m3u8' in url else ('FLV' if '.flv' in url else '?')
        host = url.split('/')[2] if '//' in url else '?'
        _add_playable(
            base, '线路{} · {} · {}'.format(index + 1, proto, host),
            {'action': 'play', 'site': site_id, 'room': room_id,
             'title': title, 'quality': quality_index, 'line': index},
        )
    xbmcplugin.setContent(_HANDLE, 'files')
    xbmcplugin.endOfDirectory(_HANDLE)


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

_HANDLE = None


def main():
    global _HANDLE
    _HANDLE = int(sys.argv[1])
    base = sys.argv[0]
    query = sys.argv[2][1:] if len(sys.argv) > 2 else ''
    params = dict(urllib.parse.parse_qsl(query))

    action = params.get('action') or 'root'
    site_id = params.get('site')
    # Log the dispatch: without it, "the action never ran" and "the action ran but
    # produced nothing" look identical from outside.
    xbmc.log('[simplelive] dispatch action={!r} site={!r}'.format(
        action, site_id), xbmc.LOGINFO)

    if action == 'root':
        view_root(base)
    elif action == 'opengrid':
        # Served in its own invocation by RunPlugin; doModal() blocking here is
        # intentional and safe.
        view_open_grid()
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
    elif action == 'opencategories' and site_id:
        # 分类浏览 stays inside the poster UI.
        view_open_categories(site_id)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
    elif action == 'openrooms' and site_id:
        view_open_rooms(site_id, params.get('sub') or '',
                        params.get('parent') or None)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
    elif action == 'site' and site_id:
        view_site(base, site_id)
    elif action == 'hot' and site_id:
        view_hot(base, site_id, int(params.get('page') or 1))
    elif action == 'categories' and site_id:
        view_categories(base, site_id)
    elif action == 'subcategories' and site_id:
        view_subcategories(base, site_id, params.get('parent'), params.get('name'))
    elif action == 'rooms' and site_id:
        view_rooms(base, site_id, params.get('sub'), params.get('parent'),
                   params.get('name') or '', int(params.get('page') or 1))
    elif action == 'search_menu':
        view_search_menu(base)
    elif action == 'search' and site_id:
        view_search(base, site_id, params.get('keyword'))
    elif action == 'quality' and site_id:
        view_quality_picker(base, site_id, params.get('room'), params.get('title') or '')
    elif action == 'lines' and site_id:
        view_lines(base, site_id, params.get('room'), params.get('title') or '',
                   params.get('quality'), params.get('qname') or '')
    elif action == 'play' and site_id and params.get('room'):
        quality = params.get('quality')
        line = params.get('line')
        player.play(_HANDLE, site_id, params.get('room'),
                    params.get('title') or '',
                    int(quality) if quality not in (None, '') else None,
                    int(line) if line not in (None, '') else None)
    elif action == 'gridplay' and site_id and params.get('room'):
        # Playback launched from the poster wall. That window is a modal add-on
        # window, so there is no plugin handle awaiting a resolved URL -- the
        # player is driven directly instead.
        quality = params.get('quality')
        line = params.get('line')
        player.play_item(site_id, params.get('room'),
                         params.get('title') or '',
                         int(quality) if quality not in (None, '') else None,
                         int(line) if line not in (None, '') else None)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
    elif action == 'danmaku' and site_id and params.get('room'):
        # The danmaku worker. Deliberately its OWN invocation: it blocks for as
        # long as playback lasts, and a plugin invocation that returns is torn
        # down -- which is why running this as a thread inside the playback
        # invocation never produced comments.
        from resources.lib import danmaku_service
        danmaku_service.run_blocking(site_id, params.get('room'))
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)
    elif action == 'rootlist':
        view_root_list(base)
    else:
        _notify('未知操作：{}'.format(action), error=True)
        xbmcplugin.endOfDirectory(_HANDLE, succeeded=False)


if __name__ == '__main__':
    main()
