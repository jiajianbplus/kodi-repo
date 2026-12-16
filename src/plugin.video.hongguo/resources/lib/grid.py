# SPDX-License-Identifier: GPL-3.0-only
"""Custom WindowXML grid home screen (方案 A).

The plug-in used to emit directory items and let Kodi's active skin draw them,
which cannot produce a poster wall.  This module owns a real window instead:
``resources/skins/Default/720p/HomeGrid.xml`` is the layout, and this file
fills it with data that already exists in the add-on.

This is now the plug-in's default home: opening the add-on lands straight on
the poster wall, no list UI in between.

Tabs:

    我的    local watch history plus favourites (instant, no network)
    剧场    the 短剧推荐 catalogue from ``Client.home``
    推荐    the 短剧热播榜 chart from ``Client.rank``
    真果鉴  the multi-station library aggregated from ``sources``
    (搜索)  a search field that reuses the 红果 ``Client.search`` feed

Each card shows a cover, a title, the episode badge (``第 1 集 · 共 95 集``) and
the watch progress (``已看 00:39`` / ``已看完`` / ``点击播放``).

Playback is deliberately *not* reimplemented here.  Selecting a card fires the
existing ``queue`` / ``zheng_queue`` plug-in action, so resume points, episode
auto-advance, stream resolution and the memory governor all keep working
exactly as they do from the list UI.

Import safety
-------------
``xbmcgui.WindowXML`` does not exist in the offline test stubs, and the class
cannot be declared at import time without it.  Everything here is therefore
plain Python; the window subclass is built on demand by :func:`open_grid` and
simply returns ``None`` when the Kodi GUI API is unavailable.
"""
import re
import threading

import xbmc
import xbmcgui

from .app import clock_text, plugin_url, safe_message
from .source_gate import GateError

# Kodi action ids (see input/actions/ActionIDs.h).
ACTION_PREVIOUS_MENU = 10
ACTION_STOP = 13
ACTION_CONTEXT_MENU = 117
ACTION_NAV_BACK = 92

# Control ids, mirrored in HomeGrid.xml.
CONTROL_TABS = (10, 11, 12, 14)
CONTROL_PANEL = 100
CONTROL_SEARCH = 13

TABS = (('recommend', '推荐'), ('theater', '剧场'), ('zheng', '真果鉴'), ('mine', '我的'))

# 剧场 content types, mirroring Client._CATEGORY_PATH / _CONTENT_TYPES.  Order
# matters: the first entry is the default and the menu lists them in this order.
#
# 'real-drama' is deliberately absent: measured against the live site it returns
# byte-identical series ids to 'short' (the site serves the same 短剧 catalogue
# for both routes), so offering it would be a menu entry that silently does
# nothing.  'comic' and 'ai-drama' do return distinct catalogues and are kept.
THEATER_TYPES = (
    ('short', '短剧'),
    ('comic', '漫画'),
    ('ai-drama', 'AI 短剧'),
)

# A poster wall with hundreds of cards is slow to build and useless to scroll;
# the list UI remains the place to browse everything.
MAX_ITEMS = 60

# Unlike a directory listing, a modal window is not killed after five seconds,
# so a cold station fetch may take a little longer than UI_DEADLINE.  Cache
# hits are still instant, and the other tabs are warmed in the background.
GRID_DEADLINE = 6.0

# Focus retry parameters: onInit fires before the skin finishes building the
# window, so getControl() can still raise and every focus API reports id=0.
# We defer and retry until the panel actually accepts focus.
FOCUS_RETRY_SECONDS = 0.5
FOCUS_RETRY_MAX = 6

_DIGITS = re.compile(r'(\d+)')


def total_episodes(card):
    """Episode count from a card badge such as ``全95集`` ('' when unknown)."""
    match = _DIGITS.search(str(card.get('badge') or ''))
    return match.group(1) if match else ''


def clip(text, limit):
    """Shorten a title for one line, the way the reference UI truncates."""
    text = ' '.join(str(text or '').split())
    return text if len(text) <= limit else text[:limit - 1] + '…'


def episode_text(number, card):
    total = total_episodes(card)
    if total:
        return '第 {} 集 · 共 {} 集'.format(number, total)
    return '第 {} 集'.format(number)


def card_source(card):
    """Station id of a card, or '' for the built-in 红果 catalogue."""
    source = card.get('source')
    if not source and ':' in str(card.get('id', '')):
        # Watch history may have lost the source field; the composite id keeps it.
        source = str(card['id']).split(':', 1)[0]
    return source or ''


class GridController(object):
    """Tab data, card rendering and the actions behind a key press.

    Kept free of ``xbmcgui`` window classes so it can be unit tested and so the
    window subclass stays a thin adapter.
    """

    def __init__(self, app, window):
        self.app = app
        self.window = window
        self.tab = 'recommend'
        self.cards = []
        self._search_results = []
        # 真果鉴 scope: '' means "all enabled stations, default category".
        # Otherwise a station id plus an optional category id from that
        # station's own ``categories()`` list.
        self.zheng_source = ''
        self.zheng_category = ''
        # 剧场 content type: short / real-drama / comic / ai-drama.
        self.theater_type = 'short'

    # -- data ----------------------------------------------------------
    def _cached(self, key, producer):
        """Deadline-bounded, disk-cached fetch that never raises."""
        try:
            result = self.app.cached_call('home', key, self.app.listing_ttl,
                                          producer, deadline=GRID_DEADLINE)
        except Exception as error:  # noqa: BLE001 - the window must still open
            self.app.log('grid {} failed: {}'.format(key, type(error).__name__))
            result = None
        return result if isinstance(result, dict) else None

    def _theater(self):
        content_type = self.theater_type or 'short'
        return self._cached(
            'grid:theater:{}'.format(content_type),
            lambda: self.app.client.home(page=1, content_type=content_type))

    def _recommend(self):
        return self._cached('grid:recommend:1',
                            lambda: self.app.client.rank('hot-drama', page=1))

    def _zheng(self):
        """Aggregate every enabled station's library into one poster wall.

        Each station exposes ``provider.home(page=1)``.  Its plain cards are
        rewritten into composite ``source:sid`` ids so the existing
        ``zheng_queue`` / ``zheng_detail`` actions keep working from the grid.

        When the user has narrowed the view with the 菜单 → 站源/分类 pickers,
        only that station (and that category) is queried, which is both faster
        and the only way to reach a station's deeper catalogue.
        """
        sources = self.app.sources
        providers = sources.all() if sources is not None else []
        if self.zheng_source:
            providers = [p for p in providers if p.id == self.zheng_source]
        rows = []
        for provider in providers:
            category = self.zheng_category or ''
            key = 'grid:zheng:{}:{}'.format(provider.id, category or '-')
            try:
                result = self._cached(
                    key,
                    lambda p=provider, c=category: p.home(page=1, category=c))
            except Exception:  # noqa: BLE001 - one station must not sink the tab
                result = None
            items = (result or {}).get('items') or []
            for card in items:
                sid = str(card.get('id') or '')
                if not sid:
                    continue
                card = dict(card)
                card['source'] = provider.id
                card['id'] = '{}:{}'.format(provider.id, sid)
                rows.append({'card': card, 'number': None, 'position': 0.0,
                             'completed': False})
                if len(rows) >= MAX_ITEMS:
                    break
            if len(rows) >= MAX_ITEMS:
                break
        return rows

    def zheng_scope_text(self):
        """Human-readable description of the current 真果鉴 scope."""
        if not self.zheng_source:
            return '全部站源'
        sources = self.app.sources
        name = self.zheng_source
        if sources is not None:
            for provider in sources.all():
                if provider.id == self.zheng_source:
                    name = provider.name
                    break
        if not self.zheng_category:
            return name
        return '{} · {}'.format(name, self._category_name(name))

    def _category_name(self, source_name):
        for provider in (self.app.sources.all() if self.app.sources else []):
            if provider.name != source_name and provider.id != self.zheng_source:
                continue
            for entry in provider.categories() or []:
                if isinstance(entry, dict):
                    if str(entry.get('id') or '') == self.zheng_category:
                        return str(entry.get('name') or self.zheng_category)
                elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                    if str(entry[0]) == self.zheng_category:
                        return str(entry[1])
        return self.zheng_category

    def theater_scope_text(self):
        """Human-readable description of the current 剧场 content type."""
        for key, label in THEATER_TYPES:
            if key == self.theater_type:
                return label
        return '短剧'

    def pick_theater_type(self):
        """菜单 → 分类：switch 剧场 between 短剧 / 真人剧 / 漫画 / AI短剧."""
        labels = [label for _, label in THEATER_TYPES]
        values = [key for key, _ in THEATER_TYPES]
        current = values.index(self.theater_type) if self.theater_type in values else 0
        choice = xbmcgui.Dialog().select('剧场 · 分类', labels, preselect=current)
        if choice < 0:
            return
        self.theater_type = values[choice]
        self.fill('theater')

    def _station_rows(self):
        """Every station the gate knows about, with why it may not be openable.

        ``Registry.all()`` only returns stations the gate currently allows, so
        listing just those hides the rest and the user has no way to learn they
        exist.  List every known station instead and tag it:

            ''           usable right now
            '未解锁'      hidden behind the source gate
            '暂未接入'    known to the gate but has no provider implementation
                         (红果 is served by Client, not a station provider, so it
                         is always reachable and must never be reported locked)
        """
        sources = self.app.sources
        if sources is None:
            return []
        allowed = {p.id: p for p in sources.all()}
        rows = []
        try:
            from .source_gate import STATIONS
            order = [station[0] for station in STATIONS]
            names = {station[0]: station[1] for station in STATIONS}
        except Exception:  # noqa: BLE001 - fall back to whatever the registry has
            order, names = [], {}
        visible = set()
        try:
            # Stations the gate currently permits (regardless of provider).
            visible = set(self.app.access.visible_ids())
        except Exception:  # noqa: BLE001 - treat as nothing gated when unknown
            pass
        for source_id in order:
            # 红果 is not a station provider: it has its own 推荐/剧场 tabs and
            # is never part of the 真果鉴 aggregate, so listing it here would
            # offer a choice that cannot do anything.
            if source_id == 'hongguo':
                continue
            provider = allowed.get(source_id)
            if provider is not None:
                note = ''
            elif source_id in visible:
                # Visible to the gate but no code behind it: not locked, just
                # not built yet (e.g. 黄果旧版).  Reporting it as 未解锁 would
                # send the user to unlock something that cannot work.
                note = '暂未接入'
            else:
                note = '未解锁'
            rows.append({'id': source_id, 'name': names.get(source_id, source_id),
                         'provider': provider, 'note': note})
        for source_id, provider in allowed.items():
            if source_id == 'hongguo':
                continue
            if not any(row['id'] == source_id for row in rows):
                rows.append({'id': source_id, 'name': provider.name,
                             'provider': provider, 'note': ''})
        return rows

    def pick_zheng_source(self):
        """菜单 → 站源：choose one station or return to 全部站源."""
        rows = self._station_rows()
        if not rows:
            self.notify('当前没有可用站源')
            return
        labels = ['全部站源']
        for row in rows:
            labels.append('{}（{}）'.format(row['name'], row['note'])
                          if row['note'] else row['name'])
        current = 0
        for index, row in enumerate(rows, 1):
            if row['id'] == self.zheng_source:
                current = index
                break
        choice = xbmcgui.Dialog().select('选择站源', labels, preselect=current)
        if choice < 0:
            return
        if choice == 0:
            self.zheng_source = ''
        else:
            row = rows[choice - 1]
            if row['note'] == '未解锁':
                self.notify('{} 尚未解锁，请到「我的 → 站源管理」设置密码后解锁'.format(row['name']))
                return
            if row['note'] == '暂未接入':
                self.notify('{} 暂未接入（还在开发中），敬请期待'.format(row['name']))
                return
            self.zheng_source = row['id']
        # A category belongs to one station; drop it when the station changes.
        self.zheng_category = ''
        self.fill('zheng')

    def pick_zheng_category(self):
        """菜单 → 分类：choose one of the selected station's categories."""
        sources = self.app.sources
        providers = sources.all() if sources is not None else []
        if self.zheng_source:
            providers = [p for p in providers if p.id == self.zheng_source]
        if not providers:
            self.notify('请先选择一个站源')
            return
        provider = providers[0]
        try:
            entries = provider.categories() or []
        except Exception:  # noqa: BLE001 - a station may fail to list categories
            entries = []
        labels, values = ['全部分类'], ['']
        for entry in entries:
            if isinstance(entry, dict):
                value, label = str(entry.get('id') or ''), str(entry.get('name') or '')
            elif isinstance(entry, (list, tuple)) and len(entry) >= 2:
                value, label = str(entry[0]), str(entry[1])
            else:
                value, label = str(entry), str(entry)
            if value and label:
                values.append(value)
                labels.append(label)
        if len(labels) == 1:
            self.notify('{} 没有可切换的分类'.format(provider.name))
            return
        current = 0
        if self.zheng_category in values:
            current = values.index(self.zheng_category)
        choice = xbmcgui.Dialog().select(
            '{} · 分类'.format(provider.name), labels, preselect=current)
        if choice < 0:
            return
        self.zheng_category = values[choice]
        self.fill('zheng')

    def _mine(self):
        """Watch history first (it carries progress), then the rest of 收藏."""
        rows = []
        seen = set()
        for row in self.app.store.recent():
            card = row.get('series') or {}
            if not card.get('id'):
                continue
            seen.add(card['id'])
            rows.append({'card': card, 'number': max(1, int(row.get('number') or 1)),
                         'position': float(row.get('position') or 0),
                         'completed': bool(row.get('completed'))})
        for card in self.app.store.favorites():
            if not card.get('id') or card['id'] in seen:
                continue
            seen.add(card['id'])
            rows.append({'card': card, 'number': None, 'position': 0.0, 'completed': False})
        return rows[:MAX_ITEMS]

    def load(self, tab):
        """Return the card rows for ``tab``; never raises."""
        if tab == 'mine':
            return self._mine()
        if tab == 'zheng':
            rows = self._zheng()
        elif tab == 'search':
            rows = [{'card': card, 'number': None, 'position': 0.0,
                     'completed': False}
                    for card in self._search_results[:MAX_ITEMS]]
        else:
            result = self._theater() if tab == 'theater' else self._recommend()
            items = (result or {}).get('items') or []
            rows = [{'card': card, 'number': None, 'position': 0.0,
                     'completed': False} for card in items[:MAX_ITEMS]]
        return self._with_progress(rows)

    def _with_progress(self, rows):
        """Attach each card's own resume point to the freshly loaded rows.

        剧场/推荐/真果鉴 cards used to render as unwatched («点击播放») and
        clicking one always restarted at episode 1 even mid-series, because
        only the 我的 tab knew about the progress table.  The resume point is
        cosmetic data -- a lookup failure must never kill the tab.
        """
        ids = [str((row.get('card') or {}).get('id') or '') for row in rows]
        try:
            progress = self.app.store.latest_progress_many(
                [value for value in ids if value]) if ids else {}
        except Exception:  # noqa: BLE001 - progress is cosmetic, never fatal
            progress = {}
        for row in rows:
            entry = progress.get(str((row.get('card') or {}).get('id') or ''))
            if entry:
                row['number'] = max(1, int(entry.get('number') or 1))
                row['position'] = float(entry.get('position') or 0)
                row['completed'] = bool(entry.get('completed'))
        return rows

    def warm_tabs(self):
        """Fill the listing cache for the network tabs before they are opened."""
        for key, producer in (('grid:theater',
                               lambda: self.app.client.home(page=1)),
                               ('grid:recommend:1',
                                lambda: self.app.client.rank('hot-drama', page=1))):
            if self.app.listing.load('home', key, self.app.listing_ttl) is not None:
                continue
            try:
                self.app.listing.save('home', key, producer())
            except Exception:  # noqa: BLE001 - warming is best effort
                pass
        # Warm each station's library so 真果鉴 opens instantly too.
        sources = self.app.sources
        if sources is not None:
            for provider in sources.all():
                key = 'grid:zheng:{}'.format(provider.id)
                if self.app.listing.load('home', key, self.app.listing_ttl) is not None:
                    continue
                try:
                    self.app.listing.save('home', key, provider.home(page=1))
                except Exception:  # noqa: BLE001 - warming is best effort
                    pass

    # -- rendering -----------------------------------------------------
    def list_item(self, row):
        card = row['card']
        item = xbmcgui.ListItem(label=clip(card.get('title'), 22))
        cover = card.get('cover') or self.app.icon
        item.setArt({'thumb': cover, 'poster': cover, 'icon': self.app.icon})
        item.setProperty('IsPlayable', 'false')
        source = card.get('source')
        if source:
            item.setProperty('source', source)
        number = row['number'] or 1
        item.setProperty('episode_text', episode_text(number, card))
        if row['number'] is None:
            item.setProperty('progress_text', '点击播放')
        elif row['completed']:
            item.setProperty('progress_text', '已看完')
        else:
            item.setProperty('progress_text', '已看 ' + clock_text(row['position']))
        return item

    def mark_tab(self):
        """Highlight exactly one tab through window properties."""
        for index, (key, _) in enumerate(TABS):
            self.window.setProperty('grid_tab_{}'.format(index), '1' if key == self.tab else '')

    def fill(self, tab=None):
        """(Re)build the panel contents for ``tab``."""
        if tab:
            self.tab = tab
        self.mark_tab()
        self.cards = self.load(self.tab)
        panel = self._panel()
        if panel is not None:
            panel.reset()
            if self.cards:
                panel.addItems([self.list_item(row) for row in self.cards])
                # selectItem makes the panel report a valid selection,
                # which is what lets setFocus actually take hold.
                try:
                    panel.selectItem(0)
                except Exception:  # noqa: BLE001 - not fatal
                    pass
        # Empty and loading are different states, and saying "empty" while a
        # cold station is still answering would be wrong.
        if self.cards:
            message = ''
        elif self.tab == 'mine':
            message = '还没有观看记录或收藏。按「返回」回到列表，先去挑一部剧吧。'
        else:
            message = '正在加载… 稍候按「菜单」选「刷新本页」即可看到内容。'
        self.window.setProperty('grid_empty', message)

    def _panel(self):
        try:
            return self.window.getControl(CONTROL_PANEL)
        except Exception:  # noqa: BLE001 - a broken skin must not kill the script
            return None

    def selected(self):
        if not self.cards:
            return None
        panel = self._panel()
        if panel is None:
            return None
        try:
            position = panel.getSelectedPosition()
        except Exception:  # noqa: BLE001
            return None
        return self.cards[position] if 0 <= position < len(self.cards) else None

    # -- actions -------------------------------------------------------
    @staticmethod
    def _queue_url(card, index):
        source = card_source(card)
        if source:
            return plugin_url('zheng_queue', source=source, series_id=card['id'], index=index)
        return plugin_url('queue', series_id=card['id'], index=index)

    @staticmethod
    def _detail(app, card):
        """``{'series':..., 'episodes':[...]}`` for either catalogue."""
        source = card_source(card)
        if source:
            return app.zheng_detail(card['id'])
        return app.details(card['id'])

    def start_index(self, row):
        """Resume at the episode the user was watching, else start at the top."""
        if row['number'] is None:
            return 0
        if not row.get('completed'):
            return max(0, row['number'] - 1)
        # 一集完整看完：从下一集继续；没有下一集（已追平/集数变化）则重看最后一集。
        detail = self.episodes_of(row['card'])
        episodes = (detail or {}).get('episodes') or []
        if episodes:
            return min(row['number'], len(episodes) - 1)
        return max(0, row['number'] - 1)

    def play(self, row):
        """Continue playing a card by driving the existing queue action."""
        self._launch(self._queue_url(row['card'], self.start_index(row)))

    def open_card(self, row):
        """OK on a card opens the drama's own menu — the grid's 选集 page.

        Clicking used to start playback immediately, which left a fresh card
        with no way to reach the episode list and made resume invisible (the
        user read this as «没有记录和继续播放»).  The menu offers the recorded
        episode first, then 选集 / 从头播放 / 收藏 / 记录管理.
        """
        card = row['card']
        favorite = self.app.store.is_favorite(card['id'])
        actions = []
        if row['number'] is not None:
            if row['completed']:
                label = '看完第 {} 集 · 从下一集继续'.format(row['number'])
            else:
                label = '继续观看 · 第 {} 集 · {}'.format(
                    row['number'], clock_text(row['position']))
            actions.append((label, lambda: self.play(row)))
        actions.append(('选集播放', lambda: self.choose_episode(row)))
        actions.append(('从第一集连续播放',
                        lambda: self._launch(self._queue_url(card, 0))))
        actions.append(('取消收藏' if favorite else '收藏本剧',
                        lambda: self.toggle_favorite(row)))
        if row['number'] is not None:
            actions.append(('移除本剧观看记录', lambda: self.remove_history(row)))
        choice = xbmcgui.Dialog().select(clip(card.get('title'), 30),
                                         [label for label, _ in actions])
        if 0 <= choice < len(actions):
            actions[choice][1]()

    def _launch(self, url):
        """Hand playback to the plug-in, keeping the grid window alive behind it.

        ``RunPlugin`` returns immediately, so the resolve still happens in a
        normal plug-in script with the service loopback it expects, and we must
        NOT close the grid window here.  If we destroyed it, Kodi would have no
        add-on window to return to when playback stops and would drop back to the
        Videos section (outside 红果短剧) — which is exactly the regression the
        user hit.

        Instead the window stays open underneath the full-screen player.  When
        the user stops playback, Kodi restores the window that was on top of the
        stack, i.e. this grid, landing them back inside 红果短剧.  The
        ``onAction`` handler (Back / Stop) closes the window, which only fires
        when the grid is actually visible again — never while the player owns the
        screen — so it cannot interrupt playback.

        The settle wait before handing off matters: the menu dialog may still be
        tearing down when ``RunPlugin`` fires, and a queue whose player starts
        during that teardown can lose the window-switch race and end up playing
        BEHIND this window («在后台全屏播放»).  Giving the window manager a beat
        to restore focus removes that race; the queue route additionally raises
        the full-screen window once the stream really opens, so both sides of
        the hand-off are covered.
        """
        xbmc.sleep(500)
        xbmc.executebuiltin('RunPlugin({})'.format(url))

    def close(self):
        try:
            self.window.close()
        except Exception:  # noqa: BLE001
            pass

    def notify(self, message):
        xbmcgui.Dialog().notification('红果短剧', message, self.app.icon)

    def episodes_of(self, card):
        """Fetch the episode list, bounded by a deadline; ``None`` when late."""
        try:
            detail = self.app.guarded(lambda: self._detail(self.app, card),
                                      deadline=GRID_DEADLINE)
        except Exception as error:  # noqa: BLE001
            self.notify('读取剧集失败：' + type(error).__name__)
            return None
        if not detail:
            self.notify('剧集还没准备好，请稍后再试')
            return None
        return detail

    @staticmethod
    def episode_labels(episodes):
        """Labels for the episode picker.

        The two catalogues disagree on shape: 红果 ``details()`` returns a list
        of episode *id strings* (the number is the position), while
        ``zheng_detail()`` returns dicts that carry their own ``number``.
        """
        labels = []
        for index, episode in enumerate(episodes):
            if isinstance(episode, dict):
                number = episode.get('number') or index + 1
            else:
                number = index + 1
            labels.append('第 {} 集'.format(number))
        return labels

    def choose_episode(self, row):
        """「菜单 → 选集播放」: pick an episode and play on from there."""
        detail = self.episodes_of(row['card'])
        if not detail:
            return
        episodes = detail.get('episodes') or []
        if not episodes:
            self.notify('这部剧暂时没有可播放的分集')
            return
        labels = self.episode_labels(episodes)
        selected = xbmcgui.Dialog().select('选择分集 · {}'.format(detail['series'].get('title', '')),
                                           labels)
        if selected < 0:
            return
        self._launch(self._queue_url(row['card'], selected))

    def toggle_favorite(self, row):
        card = row['card']
        series_id = card['id']
        if self.app.store.is_favorite(series_id):
            stored = next((item for item in self.app.store.favorites()
                           if item['id'] == series_id), card)
            added = self.app.store.toggle_favorite(stored)
        else:
            added = self.app.store.toggle_favorite(card)
        self.notify('已收藏' if added else '已取消收藏')
        self.fill()

    def remove_history(self, row):
        self.app.store.remove_history(row['card']['id'])
        self.notify('已移除本剧观看记录')
        self.fill()

    def menu(self):
        """The「菜单」key: episode picker, favourite toggle, refresh."""
        row = self.selected()
        if row is None:
            options = ['刷新本页', '搜索剧集', '站源管理', '切换到推荐', '切换到剧场',
                       '切换到真果鉴', '切换到我的']
            if self.tab == 'theater':
                # 剧场 exposes the official content types; the picker sits next
                # to 刷新 so it is the first thing reached on the remote.
                options = ['刷新本页', '搜索剧集', '站源管理',
                           '选择分类（当前：{}）'.format(self.theater_scope_text())
                           ] + options[3:]
            elif self.tab == 'zheng':
                # 真果鉴 aggregates many stations, so it needs its own scope
                # pickers; they only make sense while that tab is showing.
                options = ['刷新本页', '搜索剧集', '站源管理',
                           '选择站源（当前：{}）'.format(self.zheng_scope_text()),
                           '选择分类'] + options[3:]
            choice = xbmcgui.Dialog().select('红果短剧', options)
            if choice < 0:
                return
            if options[choice] == '站源管理':
                self.manage_sources()
                return
            if self.tab == 'theater':
                if choice == 0:
                    self.refresh()
                elif choice == 1:
                    self.search()
                elif choice == 3:
                    self.pick_theater_type()
                else:
                    self.fill(TABS[choice - 4][0])
                return
            if self.tab == 'zheng':
                if choice == 0:
                    self.refresh()
                elif choice == 1:
                    self.search()
                elif choice == 3:
                    self.pick_zheng_source()
                elif choice == 4:
                    self.pick_zheng_category()
                else:
                    self.fill(TABS[choice - 5][0])
                return
            if choice == 0:
                self.refresh()
            elif choice == 1:
                self.search()
            else:
                self.fill(TABS[choice - 3][0])
            return
        card = row['card']
        favorite = self.app.store.is_favorite(card['id'])
        options = ['选集播放', '取消收藏' if favorite else '收藏本剧', '刷新本页']
        if self.tab == 'theater':
            options.append('切换分类（当前：{}）'.format(self.theater_scope_text()))
        elif self.tab == 'zheng':
            options.append('切换站源（当前：{}）'.format(self.zheng_scope_text()))
            options.append('切换分类')
        if row['number'] is not None:
            options.append('移除本剧观看记录')
        choice = xbmcgui.Dialog().select(clip(card.get('title'), 30), options)
        if choice < 0:
            return
        action = options[choice]
        if action == '选集播放':
            self.choose_episode(row)
        elif action in ('收藏本剧', '取消收藏'):
            self.toggle_favorite(row)
        elif action == '刷新本页':
            self.refresh()
        elif action.startswith('切换分类（当前：'):
            self.pick_theater_type()
        elif action.startswith('切换站源（当前：'):
            self.pick_zheng_source()
        elif action == '切换分类':
            self.pick_zheng_category()
        elif action == '移除本剧观看记录':
            self.remove_history(row)

    def manage_sources(self):
        """站源管理：直接叠在网格之上的原生对话框。

        网格是模态窗口，无法切回列表容器，所以这里不跳 ``zheng_manage``
        目录页，而是用 Kodi 原生 Dialog 直接调 ``Access`` API。 这样用户在
        网格里按菜单就能看到「站源管理」，不必再回到旧列表界面。
        """
        try:
            from .source_gate import STATIONS
        except Exception:  # noqa: BLE001
            STATIONS = []
        access = self.app.access
        while True:
            off = access.gate_off()
            enabled = access.gate_enabled()
            unlocked = access.sources_unlocked()
            lines = []
            if off:
                lines.append('当前：已永久关闭密码锁，全部站源长期可见')
            elif enabled and unlocked:
                lines.append('当前：密码锁已开，本会话已解锁')
            elif enabled:
                lines.append('当前：密码锁已开，受限站源隐藏中')
            else:
                lines.append('当前：未启用密码锁，全部站源可见')
            lines.append('')
            lines.append('各站源状态：')
            try:
                visible = set(access.visible_ids())
            except Exception:  # noqa: BLE001
                visible = set()
            allowed = {p.id: p for p in (self.app.sources.all() if self.app.sources else [])}
            for source_id, name, restricted in STATIONS:
                if source_id == 'hongguo':
                    continue
                if source_id in allowed:
                    state = '已接入'
                elif source_id in visible:
                    state = '暂未接入'
                elif restricted:
                    state = '未解锁' if enabled else '（锁未启用）'
                else:
                    state = '（默认可见）'
                lines.append('· {}：{}'.format(name, state))
            lines.append('')
            lines.append('请选择操作：')
            options = []
            if off:
                options.append('启用密码锁（隐藏受限站源）')
            elif enabled:
                options.append('关闭密码锁（显示全部站源）')
            else:
                options.append('启用密码锁（隐藏受限站源）')
            options.append('一键显示全部站源（永久关闭密码锁）')
            choice = xbmcgui.Dialog().select('站源管理', lines + options)
            if choice < 0:
                return
            action = options[choice]
            if action.startswith('一键显示全部'):
                try:
                    access.disable_gate()
                    access.refresh(0)
                except GateError as error:
                    self.notify('无法关闭：' + safe_message(error))
                    continue
                self.notify('已永久显示全部站源')
                self.fill('zheng')
                continue
            if action.startswith('启用密码锁'):
                pin = xbmcgui.Dialog().numeric(0, '设置站源密码（3–12 位数字）', '')
                if not pin:
                    continue
                try:
                    access.enable_gate(pin)
                    access.refresh(0)
                except GateError as error:
                    self.notify('无法启用：' + safe_message(error))
                    continue
                self.notify('已启用密码锁并解锁本会话')
                self.fill('zheng')
                continue
            if action.startswith('关闭密码锁'):
                try:
                    access.disable_gate()
                    access.refresh(0)
                except GateError as error:
                    self.notify('无法关闭：' + safe_message(error))
                    continue
                self.notify('已显示全部站源')
                self.fill('zheng')
                continue

    def refresh(self):
        """Fetch the current tab again, bypassing the listing cache."""
        if self.tab == 'mine':
            self.fill()
            return
        if self.tab == 'zheng':
            self.notify('正在刷新…')
            self.app.listing.clear_cache()
            self.cards = self._with_progress(self._zheng())
            panel = self._panel()
            if panel is not None:
                panel.reset()
                if self.cards:
                    panel.addItems([self.list_item(row) for row in self.cards])
                    try:
                        panel.selectItem(0)
                    except Exception:  # noqa: BLE001
                        pass
            self.window.setProperty('grid_empty',
                                    '' if self.cards else '没有取到内容，请稍后再试。')
            return
        if self.tab == 'search':
            self.fill()
            return
        self.notify('正在刷新…')
        result = self._cached('grid:refresh:{}'.format(self.tab),
                              self._theater if self.tab == 'theater' else self._recommend)
        items = (result or {}).get('items') or []
        if items:
            # Re-seed the tab's own cache key so the next open is instant too.
            if self.tab == 'theater':
                key = 'grid:theater:{}'.format(self.theater_type or 'short')
            else:
                key = 'grid:{}:1'.format(self.tab)
            try:
                self.app.listing.save('home', key, result)
            except Exception:  # noqa: BLE001
                pass
            self.cards = self._with_progress(
                [{'card': card, 'number': None, 'position': 0.0, 'completed': False}
                 for card in items[:MAX_ITEMS]])
            panel = self._panel()
            if panel is not None:
                panel.reset()
                if self.cards:
                    panel.addItems([self.list_item(row) for row in self.cards])
                    try:
                        panel.selectItem(0)
                    except Exception:  # noqa: BLE001
                        pass
            self.window.setProperty('grid_empty', '')
        else:
            self.window.setProperty('grid_empty', '没有取到内容，请稍后再试。')

    def search(self):
        """Open the on-screen keyboard and show matching 红果 titles in the grid."""
        keyboard = xbmc.Keyboard('', '输入剧名或关键词')
        keyboard.doModal()
        if not keyboard.isConfirmed():
            return
        keyword = keyboard.getText().strip()
        if not keyword:
            return
        self.notify('正在搜索「{}」…'.format(keyword))
        try:
            result = self.app.client.search(keyword, page=1, content_type='short')
        except Exception as error:  # noqa: BLE001 - keep the window open on failure
            self.app.log('搜索失败：{}'.format(error))
            self.window.setProperty('grid_empty', '搜索失败，请稍后再试。')
            return
        items = (result or {}).get('items') or []
        self._search_results = items
        self.app.log('搜索「{}」：{} 条结果'.format(keyword, len(items)))
        self.fill('search')


def build_window_class():
    """Create the ``WindowXML`` subclass, or ``None`` without the Kodi GUI API."""
    base = getattr(xbmcgui, 'WindowXML', None)
    if base is None:
        return None

    class HomeGridWindow(base):
        """Thin adapter: all behaviour lives in :class:`GridController`.

        The constructor is intentionally *not* overridden -- SWIG's
        ``WindowXML.__init__`` is what builds the underlying window, and the
        controller is attached afterwards by :func:`open_grid`.
        """

        def onInit(self):
            self.controller.fill()
            # Warm the network tabs so switching to them is instant.
            self.app.background(self.controller.warm_tabs)
            # Defer focus: onInit fires before the skin finishes building the
            # window, so getControl(CONTROL_PANEL) can still raise and every
            # focus API reports id=0 (no highlight, dead D-pad). Retry until
            # the panel actually accepts focus.
            threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                            args=(FOCUS_RETRY_MAX,)).start()

        def _focus_when_ready(self, retries):
            """Focus the panel, retrying while the skin is still building it."""
            panel = None
            exc_text = ''
            try:
                panel = self.getControl(CONTROL_PANEL)
            except Exception as exc:  # noqa: BLE001 - skin not ready yet
                exc_text = '{}: {}'.format(type(exc).__name__, str(exc)[:80])
            xbmc.log('[红果短剧] grid getControl({}) -> {} {}'.format(
                CONTROL_PANEL, 'ok' if panel is not None else 'FAILED',
                exc_text), xbmc.LOGINFO)

            if panel is None:
                if retries > 0:
                    xbmc.log('[红果短剧] grid panel not ready, retrying '
                             '({} left)'.format(retries), xbmc.LOGINFO)
                    threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                    args=(retries - 1,)).start()
                    return
                xbmc.log('[红果短剧] grid panel never appeared',
                         xbmc.LOGWARNING)

            if self._focus_panel():
                xbmc.log('[红果短剧] grid panel focused on a retry',
                         xbmc.LOGINFO)
                return

            if retries > 0:
                threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                args=(retries - 1,)).start()
            else:
                xbmc.log('[红果短剧] grid panel focus gave up after retries',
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
                xbmc.log('[红果短剧] grid panel has items: {}'.format(
                    len(getattr(_panel, 'items', []) or [])), xbmc.LOGINFO)
            except Exception:  # noqa: BLE001
                xbmc.log('[红果短剧] grid panel not reachable yet',
                         xbmc.LOGWARNING)

            for label, call in attempts:
                try:
                    call()
                except Exception as exc:  # noqa: BLE001
                    xbmc.log('[红果短剧] focus {} raised {}'.format(
                        label, exc), xbmc.LOGWARNING)
                    continue
                try:
                    focus_id = self.getFocusId()
                except Exception:  # noqa: BLE001
                    focus_id = -1
                xbmc.log('[红果短剧] focus via {} -> id={} (want {})'.format(
                    label, focus_id, CONTROL_PANEL), xbmc.LOGINFO)
                if focus_id == CONTROL_PANEL:
                    return True

            # Nothing claimed the panel; keep the remote usable by focusing a tab.
            try:
                self.setFocus(self.getControl(CONTROL_TABS[0]))
                xbmc.log('[红果短剧] grid fell back to tab focus (id={})'.format(
                    self.getFocusId()), xbmc.LOGWARNING)
            except Exception as exc:  # noqa: BLE001
                xbmc.log('[红果短剧] tab fallback failed: {}'.format(exc),
                         xbmc.LOGWARNING)
            return False

        def onClick(self, control_id):
            if control_id in CONTROL_TABS:
                self.controller.fill(TABS[CONTROL_TABS.index(control_id)][0])
                # After switching tabs the panel now has items; move focus to it
                # so the D-pad navigates the cards, not the tab bar.
                threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                args=(FOCUS_RETRY_MAX,)).start()
            elif control_id == CONTROL_SEARCH:
                self.controller.search()
                threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                args=(FOCUS_RETRY_MAX,)).start()
            elif control_id == CONTROL_PANEL:
                row = self.controller.selected()
                if row is not None:
                    self.controller.open_card(row)
            elif control_id == 15:
                self.controller.manage_sources()
                threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                args=(FOCUS_RETRY_MAX,)).start()
            elif control_id == 16:
                self.controller.search()
                threading.Timer(FOCUS_RETRY_SECONDS, self._focus_when_ready,
                                args=(FOCUS_RETRY_MAX,)).start()

        def onAction(self, action):
            action_id = action.getId()
            if action_id in (ACTION_PREVIOUS_MENU, ACTION_NAV_BACK, ACTION_STOP):
                self.controller.close()
            elif action_id == ACTION_CONTEXT_MENU:
                self.controller.menu()

    return HomeGridWindow


def open_grid(app):
    """Open the grid window modally.  Returns False when unavailable."""
    import xbmc
    window_class = build_window_class()
    if window_class is None:
        xbmc.log('[红果短剧] 自定义窗口不可用，回退列表页', xbmc.LOGINFO)
        xbmcgui.Dialog().notification('红果短剧', '当前环境不支持自定义窗口', app.icon)
        return False
    xbmc.log('[红果短剧] 打开网格首页 HomeGrid', xbmc.LOGINFO)
    window = window_class('HomeGrid.xml', app.addon.getAddonInfo('path'), 'Default', '720p')
    window.app = app
    window.controller = GridController(app, window)
    try:
        window.doModal()
    finally:
        del window
    return True
