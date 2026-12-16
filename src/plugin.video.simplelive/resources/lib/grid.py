# -*- coding: utf-8 -*-
"""Custom WindowXML poster wall for live rooms.

Why a window instead of a normal listing: a plug-in's directory items are drawn
by whatever skin the user happens to run, so there is no way to get a poster wall
out of a plain listing. Owning the window is the only route, and it is the same
approach plugin.video.hongguo uses.

Layout lives in resources/skins/Default/720p/LiveGrid.xml. Control ids are part
of the contract with that file:

    10..14  platform tabs (哔哩哔哩 / 斗鱼 / 虎牙 / 抖音 / 快手)
    15      search button
    100     the room panel, filled with addItems()
    101     loading / empty message

Playback deliberately does NOT happen inside this window. Selecting a card
resolves a quality with the sidecar and then fires the plug-in's existing play
action through RunPlugin, so stream resolution, header injection and danmaku all
keep working exactly as they do from the list UI, and the window stays open
behind the player (Kodi restores it when playback stops, landing the user back
inside the add-on rather than in the Videos section).
"""

import os
import threading

import xbmc
import xbmcgui

from resources.lib import sidecar

# Read from addon.xml instead of hardcoding: the per-platform variants
# (plugin.video.simplelive-arm64 / -arm32 / -win64) keep their own id.
_ADDON_ID = sidecar.ADDON.getAddonInfo('id')

# Kodi action ids (see input/actions/ActionIDs.h).
ACTION_PREVIOUS_MENU = 10
ACTION_STOP = 13
ACTION_CONTEXT_MENU = 117
ACTION_NAV_BACK = 92

# Control ids, mirrored in LiveGrid.xml.
CONTROL_TABS = (10, 11, 12, 13, 14)
CONTROL_SEARCH = 15
CONTROL_PANEL = 100
CONTROL_MESSAGE = 101

# Tab order must match the control ids above.
#
# Douyu is first because that is the platform this add-on is mainly used for; the
# wall opens on it by default.
TABS = (
    ('douyu', '斗鱼'),
    ('bilibili', '哔哩哔哩'),
    ('huya', '虎牙'),
    ('douyin', '抖音'),
    ('kuaishou', '快手'),
)

# A wall of hundreds of cards is slow to build and useless to scroll; the list UI
# remains the place to browse everything.
MAX_ITEMS = 60

# Cards are fetched in the background so the window paints immediately.
FETCH_DEADLINE = 25.0


def human(number):
    """Render a viewer count the way Chinese sites do."""
    try:
        number = int(number)
    except (TypeError, ValueError):
        return str(number or '')
    if number >= 100000000:
        return '{:.1f}亿人气'.format(number / 100000000.0)
    if number >= 10000:
        return '{:.1f}万人气'.format(number / 10000.0)
    return '{}人气'.format(number)


def clip(text, limit):
    text = (text or '').strip()
    return text if len(text) <= limit else text[:limit - 1] + '…'


class GridController(object):
    """Owns the data and behaviour of the poster wall.

    Two modes, sharing one layout:

      rooms      the hot list for one platform (the default home)
      categories the platform's category tree, so drilling into 分类 stays in the
                 poster UI instead of dropping to a plain directory listing
    """

    # Item kinds produced in category mode.
    MODE_ROOMS = 'rooms'
    MODE_CATEGORIES = 'categories'

    # What the panel is currently listing.
    _VIEW_ROOMS = 'rooms'
    _VIEW_CATEGORIES = 'categories'

    def __init__(self, window, mode=None, sub_id=None, parent_id=None):
        self.window = window
        self.tab = TABS[0][0]
        self.rooms = []
        self._fetching = False
        # Category browsing state. `stack` holds the parent chain so 返回 can pop
        # back up the tree; `current` is the category being shown (None = root).
        self.mode = mode or self.MODE_ROOMS
        self.categories = []
        self.stack = []
        self.current = None
        # When set, the room view shows one category instead of the hot list.
        # `parent_id` is that category's top-level ancestor, which some platforms
        # (Kuaishou) require in order to pick the right endpoint.
        self.sub_id = sub_id
        self.parent_id = parent_id
        # Which list the panel is showing. In category mode the window can also
        # display one category's ROOMS (`_VIEW_ROOMS`); keeping both views in this
        # single window is what lets 返回 step back to the category list instead of
        # dropping the user out to the plugin listing, and it avoids a fresh plugin
        # invocation (a whole new Python process) for every level.
        self._view = self._VIEW_CATEGORIES if self.mode == self.MODE_CATEGORIES \
            else self._VIEW_ROOMS
        self._level_snapshot = []
        # Category fetch coordination. The fetch runs on a worker thread (network
        # only); the panel is painted by the GUI thread, because touching xbmcgui
        # from another thread silently does nothing.
        self._pending_categories = None
        self._fetch_error = None
        self._pending_rooms = None

    # -- data --------------------------------------------------------------

    def load_rooms(self, site_id):
        """Fetch the room list for the current view (blocking; call off-thread).

        Normally that is the platform's hot list, but when a category was chosen
        (`sub_id` set) it is that category's rooms, so drilling into 分类 keeps
        working without leaving the poster UI.
        """
        try:
            if self.sub_id:
                # parent_id is required by Kuaishou (see sidecar.category_rooms).
                return sidecar.category_rooms(site_id, self.sub_id, 1,
                                              parent_id=self.parent_id)
            return sidecar.recommend(site_id, 1)
        except sidecar.SidecarError as exc:
            self.notify(str(exc))
            return []
        except Exception as exc:  # noqa: BLE001 - never kill the window
            self.notify('读取失败：{}'.format(type(exc).__name__))
            return []

    def fill(self, tab=None, rooms=None):
        """(Re)build the panel for the current tab."""
        if tab:
            self.tab = tab
        self.mark_tab()

        if rooms is not None:
            self.rooms = rooms

        panel = self._panel()
        if panel is not None:
            try:
                panel.reset()
                if self.rooms:
                    panel.addItems([self.list_item(r) for r in self.rooms])
                    # Selecting index 0 makes the panel report a valid selection,
                    # which is what lets setFocus() actually take hold.
                    try:
                        panel.selectItem(0)
                    except Exception:  # noqa: BLE001 - not fatal
                        pass
            except Exception:  # noqa: BLE001 - a broken skin must not kill us
                pass

        if self.rooms:
            message = ''
        elif self._fetching:
            message = '正在加载…'
        else:
            message = '没有取到直播间。按「菜单」可以刷新或换个平台。'
        self.set_message(message)

    def refresh(self, tab=None, blocking=False):
        """Reload the current tab.

        With blocking=True the fetch happens on the calling thread. That matters
        on first paint: an empty panel has no focusable item, so setFocus() on it
        silently leaves focus at 0 and the D-pad never reaches the cards.

        With blocking=False the NETWORK call moves to a worker thread, but the
        painting still happens on the GUI thread via _pump_rooms(). Touching
        xbmcgui from another thread silently does nothing, which is how the panel
        ended up permanently empty when this painted straight from the worker.
        """
        if tab:
            self.tab = tab
        site_id = self.tab

        if blocking:
            self._fetching = True
            self.rooms = []
            self.fill(site_id)
            rooms = self.load_rooms(site_id)
            self._fetching = False
            self.fill(site_id, rooms)
            return

        self._fetching = True
        self.rooms = []
        self._pending_rooms = None
        self.fill()

        def worker():
            rooms = self.load_rooms(site_id)
            self._fetching = False
            self._pending_rooms = (site_id, rooms)

        threading.Thread(target=worker, daemon=True).start()
        self._pump_rooms(timeout=FETCH_DEADLINE)

    def _pump_rooms(self, timeout=25.0):
        """Wait for the room fetch, then paint it on the GUI thread."""
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            xbmc.sleep(100)
            if self._pending_rooms is not None:
                site_id, rooms = self._pending_rooms
                self._pending_rooms = None
                # Only apply if the user has not switched tabs meanwhile.
                if self.tab == site_id:
                    self.fill(site_id, rooms)
                return
            if not self._fetching:
                self.fill()
                return
        self.set_message('读取超时，请按「菜单」刷新。')

    # -- category mode -----------------------------------------------------

    def refresh_categories(self, parent=None, push=True):
        """Show one level of the category tree.

        `parent` is the sub-category dict to expand (None = the platform's root
        categories). The previous level is remembered so 返回 can pop back up.
        """
        site_id = self.tab
        import time as _time
        started = _time.time()
        self._fetching = True
        # Snapshot the level being left, so 返回 can repaint it without refetching.
        self._level_snapshot = list(self.categories)
        self.categories = []
        self.current = parent
        self.set_message('正在加载分类…')
        self.render_categories([])

        def worker():
            try:
                top = sidecar.categories(site_id)
            except sidecar.SidecarError as exc:
                self._fetch_error = str(exc)
                self._fetching = False
                return
            except Exception as exc:  # noqa: BLE001
                self._fetch_error = '读取失败：{}'.format(type(exc).__name__)
                self._fetching = False
                return

            level = top
            # Walk down to the requested parent if it is nested.
            if parent:
                level = self._descend(top, parent.get('id'))
            if level is None:
                self._fetch_error = '没有找到该分类。'
                self._fetching = False
                return

            self._fetching = False
            # Remember the level we came FROM so 返回 is a repaint, not a refetch.
            # `previous` is captured before categories is replaced below.
            if push and parent:
                self.stack.append({'node': parent, 'level': self._level_snapshot})
            # Publish the result for the main thread to paint. Touching xbmcgui
            # from a worker thread silently does nothing (the panel keeps 0
            # items), so the actual addItems() must happen on the GUI thread.
            self._pending_categories = level

        threading.Thread(target=worker, daemon=True).start()

        # Main-thread pump: wait for the worker, then paint. Kodi gives each
        # script only the thread that called doModal to talk to the GUI.
        self._pump_categories(timeout=FETCH_DEADLINE)
        # A cache hit makes this near-instant; logging it distinguishes that from
        # the multi-second full-tree fetch.
        xbmc.log('[simplelive] category level loaded in {:.1f}s ({} node(s), '
                 'depth={})'.format(_time.time() - started,
                                    len(self.categories), len(self.stack)),
                 xbmc.LOGINFO)

    def _pump_categories(self, timeout=25.0):
        """Wait for the category fetch, then paint it on the GUI thread."""
        import time as _time
        deadline = _time.time() + timeout
        while _time.time() < deadline:
            xbmc.sleep(100)
            if self._pending_categories is not None:
                level = self._pending_categories
                self._pending_categories = None
                self.categories = level
                self.render_categories(level)
                return
            if not self._fetching:
                # The worker finished without producing a level.
                if self._fetch_error:
                    self.notify(self._fetch_error)
                    self.set_message(self._fetch_error)
                self.render_categories([])
                return
        self.set_message('分类读取超时。')
        self.render_categories([])

    def _descend(self, top, sub_id):
        """Find the node with `sub_id` anywhere in the category tree."""
        for node in top:
            if str(node.get('id')) == str(sub_id):
                return node.get('children') or []
            found = self._descend(node.get('children') or [], sub_id)
            if found is not None:
                return found
        return None

    def render_categories(self, level):
        """Paint one level of the category tree into the panel."""
        panel = self._panel()
        painted = 0
        if panel is not None:
            try:
                panel.reset()
                if level:
                    items = [self.category_item(node) for node in level]
                    panel.addItems(items)
                    painted = len(items)
                    try:
                        panel.selectItem(0)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                xbmc.log('[simplelive] render_categories failed: {}'.format(exc),
                         xbmc.LOGWARNING)
        # Log the count: the panel is filled asynchronously, so this is the only
        # reliable way to tell "still loading" from "loaded nothing".
        xbmc.log('[simplelive] categories painted: {} node(s), level depth={}'
                 .format(painted, len(self.stack)), xbmc.LOGINFO)

        if level:
            self.set_message('')
        elif self._fetching:
            self.set_message('正在加载分类…')
        else:
            self.set_message('该分类下没有子分类。按「返回」回到上一级。')

    def category_cover(self, node):
        """Best available image for a category node.

        Every platform returns a `pic` for SUB-categories but NONE for the
        top-level ones (verified across all five platforms: e.g. Douyu's 网游竞技
        has no image while its 506 children all do). So a top-level card falls back
        to its first child's image, which is both available and meaningful, and
        only ends up blank when there is genuinely nothing to show.
        """
        pic = (node.get('pic') or '').strip()
        if pic:
            return pic
        for child in (node.get('children') or []):
            child_pic = (child.get('pic') or '').strip()
            if child_pic:
                return child_pic
        return ''

    def category_item(self, node):
        item = xbmcgui.ListItem(label=clip(node.get('name'), 26))
        pic = self.category_cover(node)
        if pic:
            item.setArt({'thumb': pic, 'poster': pic, 'icon': pic})
        item.setProperty('IsPlayable', 'false')
        children = node.get('children') or []
        # The panel uses ONE itemlayout for both rooms and categories, so the
        # subtitle properties are filled with category-appropriate text here
        # (`streamer`/`viewers` are the room equivalents). That keeps a single
        # layout serving both views without skin conditionals.
        item.setProperty('streamer', '{} 个子分类'.format(len(children))
                         if children else '点击查看直播间')
        item.setProperty('viewers', '')
        item.setProperty('card_sub', '{} 个子分类'.format(len(children))
                         if children else '查看直播间')
        item.setProperty('category_id', str(node.get('id') or ''))
        return item

    def go_back(self):
        """Step back one level. Returns False when there is nowhere left to go.

        Handles both kinds of step: from a category's rooms back to the category
        list, and from a sub-category back up the tree. Both are repaints, so 返回
        within the wall never leaves the wall and never exits to the plugin.
        """
        if not self.stack:
            xbmc.log('[simplelive] back: stack empty, closing the wall',
                     xbmc.LOGINFO)
            return False
        entry = self.stack.pop()
        if isinstance(entry, dict):
            view = entry.get('view') or self._VIEW_CATEGORIES
            node = entry.get('node') or {}
            level = entry.get('level')
        else:  # legacy entries
            view, node, level = self._VIEW_CATEGORIES, entry, None

        xbmc.log('[simplelive] back: {} level(s) left, restoring view={} '
                 'node={}'.format(len(self.stack), view, node.get('name')),
                 xbmc.LOGINFO)

        if view == self._VIEW_ROOMS:
            # We were showing rooms (not the category list) -- restore that list.
            self._view = self._VIEW_ROOMS
            self.sub_id = node.get('id')
            self.parent_id = node.get('parentId') or self.parent_id
            self.current = None
            self.refresh(blocking=True)
            return True

        if level is None:
            try:
                top = sidecar.categories(self.tab)
            except Exception:  # noqa: BLE001
                return False
            level = self._descend(top, node.get('parentId'))
            if level is None:
                level = top
        self._view = self._VIEW_CATEGORIES
        self.current = None
        self.categories = level
        self.render_categories(level)
        return True

    def pop_category(self):
        """Backwards-compatible alias for go_back()."""
        return self.go_back()

    def open_selected_category(self):
        """Handle a card press in category mode.

        A node with children drills into it; a leaf opens that category's room
        list, again in the poster wall.
        """
        node = self.selected_category()
        if node is None:
            return
        children = node.get('children') or []
        if children:
            self.refresh_categories(parent=node)
            return
        # Leaf: show that category's rooms IN THIS WINDOW rather than closing and
        # starting a new plugin invocation. Keeping it in-window is what makes
        # 返回 step back to this list (and is far faster: a new invocation means a
        # fresh Python process plus a fresh sidecar call).
        site_id = self.tab
        parent_id = node.get('parentId') or ''
        if not parent_id and self.stack:
            top = self.stack[-1]
            top_node = top.get('node') if isinstance(top, dict) else top
            parent_id = (top_node or {}).get('id') or ''
        self.show_category_rooms(node.get('id'), parent_id,
                                 node.get('name') or '')
        return

    def show_category_rooms(self, sub_id, parent_id, name):
        """List one category's rooms in the current window, keeping 返回 working.

        The previous category level is pushed onto the stack so 返回 returns to it
        instead of closing the window (which would dump the user back to the
        plugin listing).
        """
        import time as _time
        started = _time.time()
        if self._view == self._VIEW_CATEGORIES:
            self.stack.append({'node': {'id': sub_id, 'name': name},
                               'level': list(self.categories),
                               'view': self._VIEW_CATEGORIES})
        self._view = self._VIEW_ROOMS
        self.sub_id = sub_id
        self.parent_id = parent_id
        self.current = {'id': sub_id, 'name': name}
        self._fetching = True
        self.rooms = []
        self.set_message('正在加载「{}」…'.format(name or '分类'))
        self.fill()

        def worker():
            try:
                rooms = sidecar.category_rooms(self.tab, sub_id, 1,
                                               parent_id=parent_id)
            except Exception as exc:  # noqa: BLE001 - never kill the window
                rooms = []
                self._fetch_error = '读取失败：{}'.format(type(exc).__name__)
            self._fetching = False
            self._pending_rooms = (self.tab, rooms)

        threading.Thread(target=worker, daemon=True).start()
        self._pump_rooms(timeout=FETCH_DEADLINE)
        # Log the elapsed time: "each level is slow" was a real complaint, and
        # without a number there is no way to tell a slow fetch from a slow paint.
        xbmc.log('[simplelive] opened category rooms "{}" in {:.1f}s '
                 '({} rooms)'.format(name, _time.time() - started,
                                     len(self.rooms)), xbmc.LOGINFO)

    def selected_category(self):
        """The category node at the current panel position."""
        if not self.categories:
            return None
        panel = self._panel()
        if panel is None:
            return None
        try:
            position = panel.getSelectedPosition()
        except Exception:  # noqa: BLE001
            return None
        if 0 <= position < len(self.categories):
            return self.categories[position]
        return None

    def set_message(self, text):
        try:
            self.window.setProperty('grid_empty', text or '')
        except Exception:  # noqa: BLE001
            pass

    def mark_tab(self):
        """Highlight exactly one tab through window properties."""
        for index, (key, _label) in enumerate(TABS):
            try:
                self.window.setProperty(
                    'grid_tab_{}'.format(index), '1' if key == self.tab else '')
            except Exception:  # noqa: BLE001
                pass

    def list_item(self, room):
        item = xbmcgui.ListItem(label=clip(room.get('title'), 26))
        cover = room.get('cover') or ''
        if cover:
            item.setArt({'thumb': cover, 'poster': cover, 'icon': cover})
        item.setProperty('IsPlayable', 'false')
        item.setProperty('streamer', clip(room.get('userName') or '未知主播', 22))
        item.setProperty('viewers', human(room.get('online')))
        item.setProperty('room_id', str(room.get('roomId') or ''))
        return item

    def _panel(self):
        try:
            return self.window.getControl(CONTROL_PANEL)
        except Exception:  # noqa: BLE001
            return None

    def selected(self):
        if not self.rooms:
            return None
        panel = self._panel()
        if panel is None:
            return None
        try:
            position = panel.getSelectedPosition()
        except Exception:  # noqa: BLE001
            return None
        if 0 <= position < len(self.rooms):
            return self.rooms[position]
        return None

    # -- actions -----------------------------------------------------------

    def notify(self, message):
        try:
            xbmcgui.Dialog().notification('Simple Live', message,
                                          xbmcgui.NOTIFICATION_INFO, 4000)
        except Exception:  # noqa: BLE001
            pass

    def play(self, room):
        """Pick a quality, then hand off to the plug-in's play action.

        RunPlugin returns immediately, so resolution still happens in a normal
        plug-in script and this window stays open behind the player. Closing it
        here would leave Kodi with no add-on window to return to.
        """
        site_id = self.tab
        room_id = str(room.get('roomId') or '')
        if not room_id:
            return

        quality_index = self.choose_quality(site_id, room_id, room.get('title'))
        if quality_index is False:
            return  # user cancelled

        params = {'action': 'gridplay', 'site': site_id, 'room': room_id,
                  'title': room.get('title') or ''}
        if quality_index is not None:
            params['quality'] = quality_index
        url = 'plugin://{}/?'.format(_ADDON_ID) + '&'.join(
            '{}={}'.format(k, _quote(v)) for k, v in params.items())
        xbmc.executebuiltin('RunPlugin({})'.format(url))

    def choose_quality(self, site_id, room_id, title):
        """Ask the sidecar for qualities and let the user pick.

        Returns the chosen index, None for "auto", or False if cancelled.

        The list is built from RESOLVED tiers, not from the advertised names:
        Douyu labels three distinct tiers that all resolve to the same 4000 kbps
        stream, and showing all three made "I picked 2K60 but got 1080p" look like
        a bug in the picker. Tiers that resolve to the same stream are collapsed,
        with the duplicates noted so the name is still discoverable.
        """
        try:
            options = sidecar.tiers(site_id, room_id)
        except sidecar.SidecarError as exc:
            self.notify(str(exc))
            return False

        if not options:
            self.notify('该直播间当前未开播')
            return False

        # Collapse tiers that resolve to the same stream, keeping the first (which
        # is the highest-priority label the platform lists).
        unique = []
        seen = {}
        for option in options:
            stream = option.get('streamId') or ''
            if stream and stream in seen:
                seen[stream].append(option.get('quality'))
                continue
            entry = dict(option)
            entry['_aliases'] = []
            if stream:
                seen[stream] = entry['_aliases']
            unique.append(entry)

        labels = ['自动（最高画质）']
        for option in unique:
            bitrate = option.get('bitrate')
            name = option.get('quality') or '未知'
            if bitrate:
                # Show the real bitrate: it is the honest description of what the
                # tier delivers, and it makes two same-named tiers distinguishable.
                name = '{} · {}kbps'.format(name, bitrate)
            aliases = option.get('_aliases') or []
            if aliases:
                name = '{}（同 {}）'.format(name, '/'.join(str(a) for a in aliases))
            labels.append(name)

        selected = xbmcgui.Dialog().select(
            '清晰度 · {}'.format(clip(title, 30)), labels)
        if selected < 0:
            return False
        if selected == 0:
            return None
        return unique[selected - 1].get('index')

    def search(self):
        """Search the current platform and show the results in the wall."""
        site_id = self.tab
        keyword = xbmcgui.Dialog().input('搜索 · {}'.format(dict(TABS)[site_id]),
                                         type=xbmcgui.INPUT_ALPHANUM)
        if not keyword or not keyword.strip():
            return
        keyword = keyword.strip()
        self._fetching = True
        self.rooms = []
        self._pending_rooms = None
        self._search_failed = False
        self.fill()
        self.set_message('正在搜索「{}」…'.format(keyword))

        def worker():
            try:
                rooms = sidecar.search(site_id, keyword, 1)
            except Exception:  # noqa: BLE001
                rooms = []
                self._search_failed = True
            self._fetching = False
            self._pending_rooms = (site_id, rooms)

        threading.Thread(target=worker, daemon=True).start()
        # Paint on the GUI thread; see refresh() for why.
        self._pump_rooms(timeout=FETCH_DEADLINE)
        if not self.rooms:
            self.set_message('没有搜索到直播间。')

    def open_categories(self):
        """Open the category browser as a second poster wall.

        Drilling through categories used to fall back to a plain directory
        listing, which dropped the user out of the poster UI entirely. This keeps
        the same look by opening a grid window in "category mode".

        It is started with RunPlugin (not directly) because a window constructor
        must not block the caller -- the same rule that applies to this wall.
        """
        site_id = self.tab
        self.close()
        xbmc.executebuiltin(
            'RunPlugin(plugin://{}/?action=opencategories'
            '&site={})'.format(_ADDON_ID, _quote(site_id)))

    def menu(self):
        """Context menu on the wall.

        The frequently-used switches live here rather than only in the add-on's
        settings page, because a remote user should not have to leave the wall to
        change them.
        """
        options = [
            '刷新本页',
            '搜索',
            '分类浏览',
            '切换到下一个平台',
            '{}弹幕'.format('关闭' if self.danmaku_on() else '开启'),
            '关于',
        ]
        selected = xbmcgui.Dialog().select('菜单', options)
        if selected == 0:
            self.refresh_current()
        elif selected == 1:
            self.search()
        elif selected == 2:
            self.open_categories()
        elif selected == 3:
            index = [k for k, _ in TABS].index(self.tab)
            self.refresh(TABS[(index + 1) % len(TABS)][0])
        elif selected == 4:
            self.toggle_danmaku()
        elif selected == 5:
            self.about()

    def about(self):
        """Show the add-on version and a one-line note.

        The version is read from addon.xml at runtime, so it needs no manual
        syncing with the menu code.
        """
        from resources.lib import sidecar
        version = 'unknown'
        try:
            xml = os.path.join(sidecar.addon_path(), 'addon.xml')
            with open(xml, 'r', encoding='utf-8') as handle:
                for line in handle:
                    if 'version=' in line and '<addon' in line:
                        version = line.split('version=')[1].split('"')[1]
                        break
        except Exception:  # noqa: BLE001 - never let About fail
            pass
        xbmcgui.Dialog().ok(
            'Simple Live 直播',
            '版本：{}'.format(version),
            '斗鱼 / 哔哩哔哩 / 虎牙 / 抖音 / 快手',
        )

    def refresh_current(self):
        """Refresh whatever the panel is currently showing.

        The category tree and hot list are cached (memory + disk), so a plain
        reload would just replay the cache. "刷新本页" therefore drops the
        relevant caches first -- otherwise the menu item cannot do what its name
        says. Only disk caches are cleared; in-process caches are already fresh
        because this method just read them.
        """
        from resources.lib import sidecar
        if self._view == self._VIEW_CATEGORIES:
            sidecar.clear_category_cache(self.tab, disk=True)
            self.refresh_categories(parent=self.current)
        else:
            sidecar.clear_recommend_cache(self.tab, disk=True)
            self.refresh()

    # -- settings wrappers -------------------------------------------------

    def _setting(self, key, fallback):
        try:
            from resources.lib import sidecar
            return sidecar.ADDON.getSetting(key) or fallback
        except Exception:
            return fallback

    def _set_setting(self, key, value):
        try:
            from resources.lib import sidecar
            sidecar.ADDON.setSetting(key, value)
        except Exception:
            pass

    def danmaku_on(self):
        return self._setting('danmaku_enabled', 'true') != 'false'

    def toggle_danmaku(self):
        new_value = 'false' if self.danmaku_on() else 'true'
        self._set_setting('danmaku_enabled', new_value)
        if new_value == 'false':
            # A running session keeps streaming until playback stops, so ask it to
            # exit now rather than showing stale comments after turning it off.
            try:
                from resources.lib import danmaku_service
                danmaku_service.request_stop()
            except Exception:
                pass
        self.notify('弹幕已{}'.format(new_value == 'false' and '关闭' or '开启'))

    def set_tab(self, site_id):
        """Switch the wall to another platform, keeping this window."""
        if site_id in [k for k, _ in TABS]:
            self.refresh(site_id)

    def close(self):
        try:
            self.window.close()
        except Exception:  # noqa: BLE001
            pass


def _quote(value):
    try:
        from urllib.parse import quote
    except ImportError:  # pragma: no cover - Python 2 never happens here
        from urllib import quote
    return quote(str(value), safe='')


def build_window_class():
    """Create the WindowXML subclass, or None without the Kodi GUI API.

    xbmcgui.WindowXML does not exist in the offline test stubs, and the class
    cannot be declared at import time without it, so this is built on demand.
    """
    base = getattr(xbmcgui, 'WindowXML', None)
    if base is None:
        return None

    class LiveGridWindow(base):
        """Thin adapter: behaviour lives in GridController."""

        def onInit(self):
            # Populate first, then focus. NOTE the ordering subtlety: at the very
            # moment onInit fires the skin has NOT finished building the window
            # yet, so getControl(CONTROL_PANEL) can still raise and every focus
            # API then reports id=0 (no highlight, dead D-pad). The panel becomes
            # reachable a few hundred ms later, so the focus work is deferred and
            # retried until it actually takes.
            controller = self.controller
            # Dispatch on the VIEW, not the mode: in category mode the window can
            # also be showing one category's rooms (after a leaf was opened), and
            # that has to load rooms rather than the category tree.
            #
            # First paint is non-blocking now: the wall opens immediately (empty
            # panel + "正在加载…") and the room/category fetch runs on a worker
            # thread, painting when it returns. This used to block onInit for ~3 s
            # (a live network call) so the window appeared to hang on open. The
            # focus work below already retries until the panel actually holds
            # items, so an initially-empty panel is fine.
            if getattr(controller, '_view', controller.MODE_ROOMS) \
                    == controller._VIEW_CATEGORIES:
                controller.refresh_categories()
            else:
                controller.refresh(blocking=False)
            xbmc.log('[simplelive] grid onInit (mode={}, view={}); waiting for '
                     'the panel'.format(controller.mode,
                                        getattr(controller, '_view', '?')),
                     xbmc.LOGINFO)
            threading.Timer(0.5, self._focus_when_ready, args=(6,)).start()

        def _focus_when_ready(self, retries):
            """Focus the panel, retrying while the skin is still building it."""
            # Log the actual failure: "panel missing" and "panel exists but will
            # not take focus" need different fixes, and the exception text tells
            # them apart.
            # `self` IS the window here (this is the WindowXML subclass), so the
            # controls live on self, not on a `self.window` attribute -- that only
            # exists on GridController. Getting this wrong raises
            # "AttributeError: 'LiveGridWindow' object has no attribute 'window'"
            # and the panel never becomes reachable.
            panel = None
            exc_text = ''
            try:
                panel = self.getControl(CONTROL_PANEL)
            except Exception as exc:  # noqa: BLE001 - skin not ready yet
                exc_text = '{}: {}'.format(type(exc).__name__, str(exc)[:80])
            xbmc.log('[simplelive] grid getControl({}) -> {} {}'.format(
                CONTROL_PANEL, 'ok' if panel is not None else 'FAILED',
                exc_text), xbmc.LOGINFO)

            if panel is None:
                if retries > 0:
                    xbmc.log('[simplelive] grid panel not ready, retrying '
                             '({} left, window id={})'.format(
                                 retries, id(self)), xbmc.LOGINFO)
                    threading.Timer(0.5, self._focus_when_ready,
                                    args=(retries - 1,)).start()
                    return
                xbmc.log('[simplelive] grid panel never appeared',
                         xbmc.LOGWARNING)

            if self._focus_panel():
                xbmc.log('[simplelive] grid panel focused on a retry',
                         xbmc.LOGINFO)
                return

            if retries > 0:
                threading.Timer(0.5, self._focus_when_ready,
                                args=(retries - 1,)).start()
            else:
                xbmc.log('[simplelive] grid panel focus gave up after retries',
                         xbmc.LOGWARNING)

        def _focus_panel(self):
            """Put focus on the poster panel, trying every API Kodi offers.

            A container that reports focus id 0 has no highlight and the D-pad
            never reaches its items, so this verifies the result rather than
            assuming the call worked, and logs which approach succeeded.
            """
            attempts = (
                ('setFocus(control)', lambda: self.setFocus(
                    self.getControl(CONTROL_PANEL))),
                ('setFocusId', lambda: self.setFocusId(CONTROL_PANEL)),
                ('builtin SetFocus', lambda: xbmc.executebuiltin(
                    'SetFocus({})'.format(CONTROL_PANEL))),
            )
            # Whether the panel actually holds items is the usual reason it
            # refuses focus, so record it instead of leaving it to guesswork.
            try:
                _panel = self.getControl(CONTROL_PANEL)
                xbmc.log('[simplelive] grid panel has items: {}'.format(
                    len(getattr(_panel, 'items', []) or [])), xbmc.LOGINFO)
            except Exception:  # noqa: BLE001
                xbmc.log('[simplelive] grid panel not reachable yet',
                         xbmc.LOGWARNING)

            for label, call in attempts:
                try:
                    call()
                except Exception as exc:  # noqa: BLE001
                    xbmc.log('[simplelive] focus {} raised {}'.format(
                        label, exc), xbmc.LOGWARNING)
                    continue
                try:
                    focus_id = self.getFocusId()
                except Exception:  # noqa: BLE001
                    focus_id = -1
                xbmc.log('[simplelive] focus via {} -> id={} (want {})'.format(
                    label, focus_id, CONTROL_PANEL), xbmc.LOGINFO)
                if focus_id == CONTROL_PANEL:
                    return True

            # Nothing claimed the panel; keep the remote usable by focusing a tab.
            try:
                self.setFocus(self.getControl(CONTROL_TABS[0]))
                xbmc.log('[simplelive] grid fell back to tab focus (id={})'.format(
                    self.getFocusId()), xbmc.LOGWARNING)
            except Exception as exc:  # noqa: BLE001
                xbmc.log('[simplelive] tab fallback failed: {}'.format(exc),
                         xbmc.LOGWARNING)
            return False

        def onClick(self, control_id):
            if control_id in CONTROL_TABS:
                # Tabs always return to the room view, so switching platform
                # while browsing categories leaves category mode.
                self.controller.set_tab(TABS[CONTROL_TABS.index(control_id)][0])
            elif control_id == CONTROL_SEARCH:
                self.controller.search()
            elif control_id == CONTROL_PANEL:
                # Dispatch on what the panel is showing: in category mode it may be
                # either the category tree or a category's room list.
                view = getattr(self.controller, '_view',
                               self.controller.MODE_ROOMS)
                if view == self.controller._VIEW_CATEGORIES:
                    self.controller.open_selected_category()
                else:
                    room = self.controller.selected()
                    if room is not None:
                        self.controller.play(room)

        def onAction(self, action):
            action_id = action.getId()
            if action_id in (ACTION_PREVIOUS_MENU, ACTION_NAV_BACK, ACTION_STOP):
                # 返回 steps back through the levels we opened (category rooms ->
                # category list -> up the tree) and only closes the window when
                # there is nothing left to step back to. Previously each level was
                # a separate plugin invocation, so 返回 always exited the add-on.
                if self.controller.go_back():
                    return
                self.controller.close()
            elif action_id == ACTION_CONTEXT_MENU:
                self.controller.menu()

    return LiveGridWindow


def open_grid(addon_path, mode=None, site_id=None, sub_id=None, parent_id=None):
    """Open the poster wall modally. Returns False when unavailable."""
    window_class = build_window_class()
    if window_class is None:
        return False
    window = window_class('LiveGrid.xml', addon_path, 'Default', '720p')
    controller = GridController(window, mode=mode, sub_id=sub_id,
                                parent_id=parent_id)
    if site_id:
        controller.tab = site_id
    window.controller = controller
    try:
        window.doModal()
    finally:
        del window
    return True
