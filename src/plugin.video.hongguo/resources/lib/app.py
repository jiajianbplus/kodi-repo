# SPDX-License-Identifier: GPL-3.0-only
"""Kodi directory UI. Playback resolution is kept out of persistent storage."""
import contextlib
import json
import os
import re
import signal
import sys
import threading
import time
from urllib.parse import parse_qs, urlencode

import xbmc
import xbmcaddon
import xbmcgui
import xbmcplugin
import xbmcvfs

from .client import Client
from .danmaku_ass import write_danmaku_ass
from .listing_cache import ListingCache
from .proxy_runtime import (STATE_FILE, VERSION, local_request, safe_message,
                            service_alive)
from .source_gate import ALL_IDS, Access, GateError, station_name
from .sources import build_registry, SourceError
from .storage import Store

ADDON_ID = 'plugin.video.hongguo'
ADDON_URL = 'plugin://' + ADDON_ID + '/'
NAME = '红果短剧'
# Kodi kills a plug-in script after five seconds. Every directory action must
# hand control back well before that, so a slow station is given a hard
# deadline and its result is delivered from the background cache instead.
UI_DEADLINE = 3.2
# Resolving a stream is also bound by the same watchdog. Prefetching makes the
# usual answer instant; the cap only prevents Kodi from killing the script.
RESOLVE_DEADLINE = 3.8
# When a station is slower than the UI deadline, the previous answer is shown
# instead of an empty screen -- but only while it is still plausible. Beyond
# this the screen stays empty and the background refresh fills it in.
STALE_FALLBACK = 6 * 3600
# How long a background producer is given to finish before the screen is
# refreshed.  Some stations (青空) take ~60 s on their first request for a
# category and about 1 s afterwards, so a short wait would discard the result.
BACKGROUND_WAIT = 120


def plugin_url(action, **values):
    return ADDON_URL + '?' + urlencode(dict(action=action, **{key: str(value) for key, value in values.items() if value is not None}))


def clock_text(seconds):
    value = max(0, int(seconds))
    return '{}:{:02d}:{:02d}'.format(value // 3600, value // 60 % 60, value % 60) if value >= 3600 else '{}:{:02d}'.format(value // 60, value % 60)


def video_info(item, data):
    # getVideoInfoTag itself existed before its setters were introduced in v20.
    tag = item.getVideoInfoTag()
    if hasattr(tag, 'setTitle'):
        setters = {'title': 'setTitle', 'plot': 'setPlot', 'mediatype': 'setMediaType',
                   'tvshowtitle': 'setTvShowTitle', 'season': 'setSeason', 'episode': 'setEpisode',
                   'playcount': 'setPlaycount', 'duration': 'setDuration', 'genre': 'setGenres'}
        for key, value in data.items():
            setter = getattr(tag, setters.get(key, ''), None)
            if setter is not None:
                setter(value)
    else:
        item.setInfo('video', data)


class _DeviceStore:
    """Persists the registered 红果 device pair in the add-on's KV store.

    ``device_register.DeviceRegistry`` only needs ``load()``/``save(dict)``; the
    pair must survive restarts or every launch would register a new device and
    upstream would start refusing them.
    """

    KEY = 'hongguo_device'

    def __init__(self, store):
        self.store = store

    def load(self):
        try:
            # ttl=0 would expire immediately; the device pair never expires.
            return self.store.kv_get(self.KEY, 10 * 365 * 24 * 3600)
        except Exception:
            return None

    def save(self, value):
        try:
            self.store.kv_set(self.KEY, value)
        except Exception:
            pass


class App:
    def __init__(self, argv):
        self.handle = int(argv[1]) if len(argv) > 1 else -1
        self.params = {key: values[-1] for key, values in parse_qs(argv[2][1:] if len(argv) > 2 else '').items()}
        self.addon = xbmcaddon.Addon(ADDON_ID)
        self.profile = xbmcvfs.translatePath(self.addon.getAddonInfo('profile'))
        self.store = Store(self.profile)
        self.icon = os.path.join(self.addon.getAddonInfo('path'), 'resources', 'icon.png')
        self.timeout = self.setting_int('timeout', 12, 8, 45)
        self.quality = self.setting_int('max_quality', 1080, 480, 1080)
        if self.quality not in (480, 720, 1080):
            self.quality = 1080
        self.client = Client(timeout=self.timeout, max_quality=self.quality,
                             cache_dir=os.path.join(self.profile, 'cache'), logger=self.log,
                             device_store=_DeviceStore(self.store))
        self._sources = None
        self._access = None
        self.finished = False
        self.listing = ListingCache(os.path.join(self.profile, 'lcache'), self.log)
        # Re-entering a category within this window renders with no network at all.
        self.listing_ttl = min(600, self.setting_int('home_cache_ttl', 5, 0, 30) * 60)
        self.deadline = UI_DEADLINE
        self.folder_action = self.params.get('action', 'root') not in ('play', 'queue', 'favorite', 'remove_history', 'settings', 'diagnostics', 'clear_cache', 'info', 'backup', 'restore', 'zheng_play', 'zheng_queue', 'zheng_favorite', 'zheng_remove_history')
        self._adaptive = None
        self._ffmpegdirect = None
        threading.Thread(target=self.listing.prune, daemon=True).start()

    def setting_int(self, key, default, minimum, maximum):
        try:
            return max(minimum, min(maximum, int(self.addon.getSetting(key))))
        except ValueError:
            return default

    def log(self, message):
        xbmc.log('[{}] {}'.format(ADDON_ID, message), xbmc.LOGINFO if self.addon.getSetting('debug') == 'true' else xbmc.LOGDEBUG)

    # ------------------------------------------------------------------
    # Responsiveness helpers: never let a slow station exceed Kodi's limit
    # ------------------------------------------------------------------
    def guarded(self, producer, fallback=None, deadline=None):
        """Run ``producer`` under a hard deadline, returning ``fallback`` if late.

        The producer keeps running in the background, so a slow response still
        lands in the cache for the next visit instead of being wasted.
        """
        box = {}

        def worker():
            try:
                box['value'] = producer()
            except Exception as error:  # noqa: BLE001 - re-raised below
                box['error'] = error

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(self.deadline if deadline is None else deadline)
        if 'value' in box:
            return box['value']
        if 'error' in box:
            raise box['error']
        return fallback

    def cached_call(self, kind, key, ttl, producer, deadline=None):
        """Cached producer: instant when fresh, deadline-bounded when not."""
        if ttl > 0:
            cached = self.listing.load(kind, key, ttl)
            if cached is not None:
                return cached
        container = xbmc.getInfoLabel('Container.FolderPath') or ''
        box = {}

        def worker():
            try:
                box['value'] = producer()
            except Exception as error:  # noqa: BLE001 - re-raised below
                box['error'] = error

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        thread.join(self.deadline if deadline is None else deadline)
        if 'value' in box:
            self.listing.save(kind, key, box['value'])
            return box['value']
        if 'error' in box:
            raise box['error']
        # Still running. Let it finish in the background, then refresh the
        # screen if the user is still looking at this very directory.
        self._defer(thread, box, kind, key, container)
        # Show the previous answer rather than an empty screen, but only while
        # it is still plausibly current: a listing from a week ago rendered as
        # if it were fresh is worse than showing nothing.
        return self.listing.load(kind, key, STALE_FALLBACK)

    def _defer(self, thread, box, kind, key, container):
        """Let a slow station finish in the background, then refresh the screen.

        The wait must be generous: 青空's first request for a category takes
        about a minute server-side (later ones are served from its cache in a
        second).  Waiting only ``timeout + 15`` seconds made the waiter give up
        before the value existed, so nothing was saved and no refresh happened --
        which is why the listing looked like it never refreshed until the user
        manually re-entered, by which time the station's own cache was warm.
        """
        def waiter():
            thread.join(timeout=BACKGROUND_WAIT)
            if 'value' not in box:
                return
            self.listing.save(kind, key, box['value'])
            try:
                if container and xbmc.getInfoLabel('Container.FolderPath') != container:
                    return
            except Exception:
                return
            with contextlib.suppress(Exception):
                xbmc.executebuiltin('Container.Refresh')

        threading.Thread(target=waiter, daemon=True).start()

    def background(self, target, *args):
        """Fire-and-forget warm-up (next page, upcoming episode URLs)."""
        try:
            threading.Thread(target=target, args=args, daemon=True).start()
        except Exception:
            pass

    def ffmpegdirect_available(self):
        """True when Kodi ships inputstream.ffmpegdirect.

        Measured on a real CoreELEC box: handing HLS to ffmpegdirect starts
        playback about one second sooner than Kodi's built-in HLS player
        (2.2-2.7 s vs 3.3-3.6 s).  It is optional, so when it is missing the
        built-in player is used unchanged.
        """
        cached = getattr(self, '_ffmpegdirect', None)
        if cached is None:
            try:
                xbmcaddon.Addon('inputstream.ffmpegdirect')
                cached = True
            except Exception:
                cached = False
            self._ffmpegdirect = cached
        return cached

    def apply_stream_type(self, item, result):
        """Give Kodi the right MIME type and player for the resolved stream."""
        url = str(result.get('url') or '')
        quality = str(result.get('quality') or '')
        is_hls = url.endswith('.m3u8') or quality.upper() == 'HLS'
        item.setContentLookup(False)
        # NOTE: do NOT force inputstream.adaptive here. Kodi's built-in HLS
        # player handles our loopback proxy correctly, while adaptive fails to
        # download the rewritten playlist (verified on a real CoreELEC box).
        if is_hls:
            item.setMimeType('application/vnd.apple.mpegurl')
            # ffmpegdirect is optional but measurably faster to start; fall back
            # to Kodi's built-in HLS player when it is not installed.
            if self.ffmpegdirect_available():
                item.setProperty('inputstream', 'inputstream.ffmpegdirect')
                item.setProperty('inputstream.ffmpegdirect.manifest_type', 'hls')
        else:
            item.setMimeType('video/mp4')
        return is_hls

    def prefetch_streams(self, source, episodes, limit=2):
        """Ask the background service to resolve the next episodes in advance."""
        payload = [{'id': ep.get('id'), 'play_url': ep.get('play_url'),
                    'page_url': ep.get('page_url'),
                    'play_urls': list(ep.get('play_urls') or [])} for ep in episodes]
        self._prefetch({'source': source, 'episodes': payload, 'limit': limit})

    def _prefetch(self, payload):
        """Warm the service and hand it a prefetch request.

        Runs on a worker thread but waits briefly for the request to be
        dispatched: the plug-in process exits as soon as the listing is
        rendered, and a request that was never written would leave the next
        episode unresolved. The service keeps working on it afterwards, so the
        wait only covers the hand-off, not the resolution itself.
        """
        done = threading.Event()

        def worker():
            try:
                state = self.ensure_service()
                local_request(state, 'prefetch', payload, timeout=3)
            except Exception:
                pass
            finally:
                done.set()

        threading.Thread(target=worker, daemon=True).start()
        done.wait(2.2)

    @property
    def sources(self):
        if self._sources is None:
            self._sources = build_registry(timeout=self.timeout, logger=self.log,
                                           access=self.access)
        return self._sources

    @property
    def access(self):
        """The station-source lock and user permissions, loaded lazily.

        Another process (the service, or a second window) may have changed the
        document since this process started, so it is re-read when the file
        changed on disk.
        """
        if self._access is None:
            self._access = Access(self.profile, logger=self.log)
        else:
            self._access.refresh()
        return self._access

    def bind_live_session(self):
        """Make sure the session the lock is anchored to exists.

        The session token is written by the playback service when it starts; if
        it has not started yet, starting it here guarantees the unlock recorded
        now belongs to a concrete Kodi run and will not outlive a restart.
        """
        access = self.access
        try:
            self.ensure_service()
        except Exception:
            # Without the service the lock still works and fails closed; the
            # session file is created on demand by the access layer.
            pass
        access.bind_session(None)
        return access

    def finish(self, succeeded=True):
        if self.handle >= 0 and not self.finished:
            xbmcplugin.endOfDirectory(self.handle, succeeded=succeeded, cacheToDisc=False)
            self.finished = True

    def begin(self, content='tvshows', title=NAME):
        xbmcplugin.setContent(self.handle, content)
        xbmcplugin.setPluginCategory(self.handle, title)

    def entry(self, label, action, folder=True, playable=False, plot='', context=None, **values):
        item = xbmcgui.ListItem(label=label)
        item.setArt({'icon': self.icon, 'thumb': self.icon})
        item.setProperty('IsPlayable', 'true' if playable else 'false')
        video_info(item, {'title': label, 'plot': plot})
        if context:
            item.addContextMenuItems(context)
        xbmcplugin.addDirectoryItem(self.handle, plugin_url(action, **values), item, isFolder=folder)

    def details(self, series_id, refresh=False):
        if not re.fullmatch(r'[0-9]{1,30}', str(series_id)):
            raise ValueError('请输入有效的数字剧集 ID')
        detail = None if refresh else self.store.detail(series_id)
        if detail is not None and not isinstance(detail.get('vertical'), dict):
            # 旧版本或网页兜底写入的缓存没有竖屏标记：竖屏剧会退回用户的
            # 全局显示模式（拉伸/放大铺满），这正是「竖屏被拉伸横屏」的
            # 成因之一，所以这种缓存直接作废重取。
            detail = None
        if detail is None:
            detail = self.client.detail(series_id)
            self.store.cache_detail(detail)
        return detail

    def add_card(self, card, suffix='', recent=False):
        label = card['title'] + suffix
        item = xbmcgui.ListItem(label=label)
        item.setProperty('IsPlayable', 'false')
        cover = card.get('cover') or self.icon
        item.setArt({'thumb': cover, 'poster': cover, 'fanart': cover,
                     'banner': cover, 'icon': self.icon})
        parts = [value for value in (card.get('badge'), card.get('tags'), card.get('description')) if value]
        plot = '\n'.join(parts)
        info = {'title': card['title'], 'plot': plot or label, 'mediatype': 'tvshow',
                'genre': card.get('tags', '').split(' · ') if card.get('tags') else []}
        if card.get('year'):
            info['year'] = card['year']
        if card.get('cast'):
            info['cast'] = card['cast']
        if card.get('director'):
            info['director'] = card['director']
        video_info(item, info)
        favorite = self.store.is_favorite(card['id'])
        source = card.get('source')
        if not source and ':' in str(card.get('id', '')):
            # 观看记录里 source 字段可能缺失，从复合 ID 反推站源。
            source = str(card['id']).split(':', 1)[0]
        if source:
            episodes_url = plugin_url('zheng_episodes', source=source, series_id=card['id'])
            refresh = plugin_url('zheng_episodes', source=source, series_id=card['id'], refresh=1)
            queue = plugin_url('zheng_queue', source=source, series_id=card['id'], index=0)
            fav = plugin_url('zheng_favorite', source=source, series_id=card['id'])
            remove = plugin_url('zheng_remove_history', source=source, series_id=card['id'])
        else:
            episodes_url = plugin_url('episodes', series_id=card['id'])
            refresh = plugin_url('episodes', series_id=card['id'], refresh=1)
            queue = plugin_url('queue', series_id=card['id'], index=0)
            fav = plugin_url('favorite', series_id=card['id'])
            remove = plugin_url('remove_history', series_id=card['id'])
        context = [('取消收藏' if favorite else '收藏本剧', 'RunPlugin({})'.format(fav)),
                   ('从第一集连续播放', 'RunPlugin({})'.format(queue)),
                   ('刷新剧集详情', 'Container.Update({})'.format(refresh))]
        if recent:
            context.append(('移除本剧观看记录', 'RunPlugin({})'.format(remove)))
        item.addContextMenuItems(context)
        xbmcplugin.addDirectoryItem(self.handle, episodes_url, item, isFolder=True)

    # Friendly labels for the newly ported official content types.
    _TYPE_LABELS = {
        'short': '短剧',
        'comic': '漫剧',
        'comic-drama': '漫画',
        'ai-drama': 'AI 短剧',
        'real-drama': '真人剧',
    }

    # 热播榜 = curated charts from /rank/<key>.
    #
    # Measured on the live site by collecting three pages of series ids from
    # every feed and diffing them.  Two of the four rankings turned out to be
    # byte-identical to feeds reachable elsewhere, so they are NOT listed here:
    #   hot-real-drama  == 短剧推荐 (/category?tab=1)  -> 100% the same list
    #   hot-ai-drama    == AI 短剧 catalogue            -> 100% the same list
    # Listing them would put the same content behind two different names,
    # which is exactly the duplication being removed.
    _RANK_LABELS = (
        ('short', '短剧热播榜'),
        ('comic-drama', '漫画热播榜'),
    )    # 分类精选 = the real catalogues from /category, as ordered feeds.
    #
    # Only dimensions the server actually honours are offered.  Verified by
    # diffing returned ids:
    #   tab=1 真人剧, tab=2 漫画   -> genuinely different catalogues
    #   sort_type=*                -> IGNORED (every value falls back to 1, so a
    #                                 "最新上架" entry would silently show the
    #                                 same list)
    #   category=/category_ids=/topic=/gender=/time=  -> all IGNORED
    # An entry that does nothing when tapped is worse than no entry.
    #
    # 真人剧 is absent because /category?tab=1 IS the 短剧推荐 entry already on
    # the home screen (100% overlap measured).  漫画 is kept even though a
    # 漫画热播榜 exists: the two share 0% of their items, so they are genuinely
    # different feeds rather than the same one renamed -- the labels are worded
    # to make that obvious.
    _BROWSE_LABELS = (
        ('comic', '漫画全集'),
        ('ai', 'AI 短剧'),
    )

    def root(self):
        # The poster wall (网格首页) is now the default home and is reached
        # straight from dispatch().  The original list directory UI has been
        # retired, so this route simply hands off to the grid.
        self.grid()

    def rank_menu(self):
        self.begin(title='热播榜')
        for key, label in self._RANK_LABELS:
            self.entry(label, 'rank', content_type=key, folder=True)
        self.finish()

    def catalog_menu(self):
        """分类精选: browse each real catalogue. Distinct from 热播榜."""
        self.begin(title='分类精选')
        for tab, label in self._BROWSE_LABELS:
            self.entry(label, 'browse', tab=tab, folder=True)
        self.finish()

    def browse(self):
        tab = self.params.get('tab', 'real')
        page = max(1, min(100, int(self.params.get('page', 1))))
        refresh = self.params.get('refresh') == '1'
        title = next((label for key, label in self._BROWSE_LABELS if key == tab),
                     '分类精选')
        self.begin(content='tvshows', title='{} · 第 {} 页'.format(title, page))
        cache_ttl = self.setting_int('home_cache_ttl', 2, 0, 30) * 60
        key = 'browse:{}:{}'.format(tab, page)
        result = None if refresh else (self.store.kv_get(key, cache_ttl) if cache_ttl > 0 else None)
        if result is None:
            result = self.guarded(lambda: self.client.browse(tab, page))
            if result is None:
                result = {'items': [], 'has_more': False}
            elif cache_ttl > 0:
                self.store.kv_set(key, result)
        if page == 1:
            self.entry('↻ 刷新当前页', 'browse', tab=tab, page=page, refresh=1)
        for card in result['items']:
            self.add_card(card)
        if result.get('has_more'):
            self.entry('下一页 →', 'browse', tab=tab, page=page + 1)
        if not result['items']:
            xbmcgui.Dialog().notification(NAME, '这一页没有可用内容', self.icon)
        self.finish()

    def bookshelf(self):
        self.begin(title='我的书架')
        self.entry('我的收藏', 'favorites')
        self.entry('最近观看', 'recent')
        self.entry('站源管理（密码锁 / 用户）', 'zheng_manage')
        self.entry('备份收藏与观看记录', 'backup', folder=False)
        self.entry('恢复备份', 'restore', folder=False)
        self.finish()

    def rank(self):
        content_type = self.params.get('content_type', 'short')
        page = max(1, min(100, int(self.params.get('page', 1))))
        refresh = self.params.get('refresh') == '1'
        rank_key = self.client._RANK_KEYS.get(content_type, 'hot-drama')
        title = '{}热播榜'.format(self._TYPE_LABELS.get(content_type, '短剧')) + ' · 第 {} 页'.format(page)
        self.begin(content='tvshows', title=title)
        cache_ttl = self.setting_int('home_cache_ttl', 2, 0, 30) * 60
        key = 'rank:{}:{}'.format(content_type, page)
        result = None if refresh else (self.store.kv_get(key, cache_ttl) if cache_ttl > 0 else None)
        if result is None:
            result = self.guarded(lambda: self.client.rank(rank_key, page))
            if result is None:
                result = {'items': [], 'has_more': False}
            elif cache_ttl > 0:
                self.store.kv_set(key, result)
        if page == 1:
            self.entry('↻ 刷新当前页', 'rank', content_type=content_type, page=page, refresh=1)
        for card in result['items']:
            self.add_card(card)
        if result.get('has_more'):
            self.entry('下一页 →', 'rank', content_type=content_type, page=page + 1)
        if not result['items']:
            xbmcgui.Dialog().notification(NAME, '这一页没有可用内容', self.icon)
        self.finish()

    def catalog(self):
        content_type = self.params.get('content_type', 'short')
        page = max(1, min(100, int(self.params.get('page', 1))))
        refresh = self.params.get('refresh') == '1'
        title = '{} · 第 {} 页'.format(self._TYPE_LABELS.get(content_type, '短剧推荐'), page)
        self.begin(content='tvshows', title=title)
        cache_ttl = self.setting_int('home_cache_ttl', 2, 0, 30) * 60
        key = 'catalog:{}:{}'.format(content_type, page)
        result = None if refresh else (self.store.kv_get(key, cache_ttl) if cache_ttl > 0 else None)
        if result is None:
            result = self.guarded(lambda: self.client.home(page=page, content_type=content_type))
            if result is None:
                result = {'items': [], 'has_more': False}
            elif cache_ttl > 0:
                self.store.kv_set(key, result)
        if page == 1:
            self.entry('↻ 刷新当前页', 'catalog', content_type=content_type, page=page, refresh=1)
        for card in result['items']:
            self.add_card(card)
        if result.get('has_more'):
            self.entry('下一页 →', 'catalog', content_type=content_type, page=page + 1)
        if not result['items']:
            xbmcgui.Dialog().notification(NAME, '这一页没有可用内容', self.icon)
        self.finish()

    def search_menu(self):
        content_type = self.params.get('content_type', 'short')
        # If called from the generic search entry, present all content types.
        if content_type == 'all':
            self.begin(title='搜索')
            for key, label in self._TYPE_LABELS.items():
                self.entry('搜索' + label, 'search_menu', content_type=key)
            self.finish()
            return
        self.begin(title='搜索' + self._TYPE_LABELS.get(content_type, '短剧'))
        self.entry('输入关键词…', 'search', content_type=content_type)
        for keyword in self.store.searches(content_type):
            self.entry(keyword, 'search', content_type=content_type, keyword=keyword)
        self.finish()

    def search(self):
        content_type = self.params.get('content_type', 'short')
        keyword = self.params.get('keyword', '').strip()
        if not keyword:
            keyboard = xbmc.Keyboard('', '输入剧名或关键词')
            keyboard.doModal()
            if not keyboard.isConfirmed():
                return self.finish(False)
            keyword = keyboard.getText().strip()
        if not keyword:
            return self.finish(False)
        if len(keyword) > 80:
            raise ValueError('搜索词请控制在 80 个字以内')
        page = max(1, min(100, int(self.params.get('page', 1))))
        refresh = self.params.get('refresh') == '1'
        self.store.remember_search(keyword, content_type)
        self.begin(title='{} · 第 {} 页'.format(keyword, page))
        cache_ttl = min(120, self.setting_int('home_cache_ttl', 2, 0, 30) * 60)
        key = 'search:{}:{}:{}'.format(content_type, keyword, page)
        result = None if refresh else (self.store.kv_get(key, cache_ttl) if cache_ttl > 0 else None)
        if result is None:
            result = self.guarded(lambda: self.client.search(keyword, page=page, content_type=content_type))
            if result is None:
                result = {'items': [], 'has_more': False}
            elif cache_ttl > 0:
                self.store.kv_set(key, result)
        if page == 1:
            self.entry('↻ 刷新当前搜索', 'search', keyword=keyword, content_type=content_type, page=page, refresh=1)
        for card in result['items']:
            self.add_card(card)
        if result.get('has_more'):
            self.entry('下一页 →', 'search', keyword=keyword, content_type=content_type, page=page + 1)
        if not result['items']:
            xbmcgui.Dialog().notification(NAME, '没有找到匹配内容，可换用剧集 ID / 官网链接打开', self.icon)
        self.finish()

    def open_id(self):
        keyboard = xbmc.Keyboard('', '输入数字剧集 ID，或含 series_id 的官网链接')
        keyboard.doModal()
        if not keyboard.isConfirmed():
            return self.finish(False)
        text = keyboard.getText().strip()
        series_id = text if re.fullmatch(r'[0-9]{1,30}', text) else ''
        if not series_id:
            match = re.search(r'(?:series_id|book_id)=([0-9]{1,30})(?:\D|$)', text)
            if match:
                series_id = match.group(1)
        if not series_id:
            raise ValueError('未找到剧集 ID。支持数字 ID 或含 series_id / book_id 的完整链接。')
        self.params = {'series_id': series_id}
        self.episodes()

    def make_episode(self, detail, index, label=None, queued=False, offset=None):
        series = detail['series']
        episode_id = detail['episodes'][index]
        number = index + 1
        title = '{} · 第 {} 集'.format(series['title'], number)
        item = xbmcgui.ListItem(label=label or '第 {:02d} 集'.format(number))
        item.setProperty('IsPlayable', 'true')
        item.setProperty('ForceResolvePlugin', 'true')
        item.setContentLookup(False)
        item.setArt({'thumb': series.get('cover') or self.icon, 'poster': series.get('cover') or self.icon, 'icon': self.icon})
        progress = self.store.episode_progress(series['id'], episode_id)
        info = {'title': title, 'tvshowtitle': series['title'], 'season': 1,
                'episode': number, 'mediatype': 'episode', 'plot': series.get('description', ''),
                'playcount': 1 if progress and progress['completed'] else 0}
        if progress and progress['duration'] > 0:
            info['duration'] = int(progress['duration'])
        video_info(item, info)
        item.addContextMenuItems([
            ('从此集连续播放', 'RunPlugin({})'.format(plugin_url('queue', series_id=series['id'], index=index))),
            ('收藏 / 取消收藏本剧', 'RunPlugin({})'.format(plugin_url('favorite', series_id=series['id']))),
        ])
        url = plugin_url('play', series_id=series['id'], episode_id=episode_id,
                         index=index, queued=1 if queued else None, offset=offset)
        return url, item

    def episodes(self):
        series_id = str(self.params['series_id'])
        # 站源剧集的 ID 形如 "hanxiaoquan:4566"。历史记录里若丢失了 source
        # 字段，入口会退化成红果的 episodes，这里兜底转回站源路径。
        if ':' in series_id:
            source = series_id.split(':', 1)[0]
            if source:
                self.params['source'] = source
                return self.zheng_episodes()
        detail = self.details(series_id, refresh=self.params.get('refresh') == '1')
        series, episodes = detail['series'], detail['episodes']
        self.begin('episodes', '{} · {} 集'.format(series['title'], len(episodes)))
        all_progress = self.store.series_progress(series_id)
        latest = max(all_progress.values(), key=lambda item: item['updated']) if all_progress else None
        if 'start' not in self.params:
            if latest and latest['episode_id'] in episodes:
                index = episodes.index(latest['episode_id'])
                if latest['completed'] and index + 1 < len(episodes):
                    index += 1
                label = '继续观看 · 第 {} 集'.format(index + 1)
                if not latest['completed']:
                    label += ' · ' + clock_text(latest['position'])
                # A queue (not a single item) so the episode auto-advances to the
                # next one when it finishes, and resume is still confirmed upfront.
                self.entry(label, 'queue', folder=False, series_id=series_id, index=index,
                           plot='从该集开始连续播放，播完自动进入下一集；开播前可确认是否续播。')
            self.entry('从第一集连续播放', 'queue', folder=False, series_id=series_id, index=0,
                       plot='创建 Kodi 视频播放队列，每集开始播放时重新解析地址。')
            self.entry('取消收藏本剧' if self.store.is_favorite(series_id) else '收藏本剧', 'favorite', folder=False, series_id=series_id)
            self.entry('剧情简介', 'info', folder=False, series_id=series_id, plot=series.get('description', ''))
        group_size = self.setting_int('group_size', 50, 20, 100)
        if len(episodes) > group_size and 'start' not in self.params:
            for start in range(0, len(episodes), group_size):
                self.entry('第 {} – {} 集'.format(start + 1, min(start + group_size, len(episodes))),
                           'episodes', series_id=series_id, start=start)
        else:
            start = max(0, int(self.params.get('start', 0)))
            for index in range(start, min(start + group_size, len(episodes))):
                url, item = self.make_episode(detail, index)
                xbmcplugin.addDirectoryItem(self.handle, url, item, isFolder=False)
        self.finish()
        # 列表已经渲染完成，再让后台服务预热前两集地址；失败也不影响本次操作。
        self.prefetch_hongguo(episodes[:3], limit=3)

    def prefetch_hongguo(self, episode_ids, limit=2):
        """让后台服务提前解析红果分集地址，点播时省掉签名与接口往返。"""
        self._prefetch({'source': 'hongguo',
                        'episodes': [str(e) for e in episode_ids][:limit],
                        'max_quality': self.quality, 'limit': limit})

    def favorites(self):
        self.begin(title='我的收藏')
        cards = self.store.favorites()
        for card in cards:
            self.add_card(card)
        if not cards:
            self.entry('暂无收藏 · 在剧集上长按确定 / 按 C 收藏', 'info', folder=False)
        self.finish()

    def recent(self):
        self.begin(title='最近观看')
        records = self.store.recent()
        for row in records:
            suffix = ' · 第 {} 集 · {}'.format(row['number'], '已看完' if row['completed'] else clock_text(row['position']))
            self.add_card(row['series'], suffix=suffix, recent=True)
        if not records:
            self.entry('暂无观看记录', 'info', folder=False)
        self.finish()

    def favorite(self):
        series_id = self.params['series_id']
        if self.store.is_favorite(series_id):
            card = next(card for card in self.store.favorites() if card['id'] == series_id)
        else:
            card = self.details(series_id)['series']
        added = self.store.toggle_favorite(card)
        xbmcgui.Dialog().notification(NAME, '已收藏' if added else '已取消收藏', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def remove_history(self):
        self.store.remove_history(self.params['series_id'])
        xbmc.executebuiltin('Container.Refresh')

    def info(self):
        series_id = self.params.get('series_id')
        if not series_id:
            return
        series = self.zheng_detail(series_id)['series'] if ':' in series_id else self.details(series_id)['series']
        xbmcgui.Dialog().textviewer(series['title'], '\n\n'.join(value for value in (series.get('badge'), series.get('tags'), series.get('description')) if value) or '暂无简介')

    def settings(self):
        self.addon.openSettings()

    def grid(self):
        """Open the custom WindowXML poster wall (方案 A).

        This is now the plug-in's default home.  A modal ``WindowXML`` may stay
        open for as long as the user keeps it, which is far longer than Kodi's
        five second directory-script watchdog, so the window must run in a
        ``RunPlugin`` context (``handle == -1``) that is not time-bound.

        When the plug-in is opened normally Kodi launches a *directory* script
        for the root.  We hand the window off to a ``RunPlugin`` invocation and
        end this directory script *without* committing a listing, so the poster
        wall appears immediately and pressing Back from it returns straight to
        wherever the user came from (and exits the plug-in) instead of dropping
        into an empty listing that would re-open the grid in a loop.
        """
        if self.handle == -1:
            from .grid import open_grid
            open_grid(self)
        else:
            from .grid import open_grid  # noqa: F401 - keep import local
            xbmc.executebuiltin('RunPlugin({})'.format(plugin_url('grid')))
            # Intentionally do NOT call self.finish() here.  Committing a
            # directory listing (endOfDirectory) would (a) flash an empty list
            # for a frame before the poster wall and (b) leave a container that
            # Back returns into, which re-runs the grid and loops.  Ending the
            # directory script without a listing means there is nothing behind
            # the modal window, so Back simply exits the plug-in.
            return

    def warm_service(self):
        """Start the background playback service if it is not running yet.

        Kodi does not always auto-start the bundled service after the add-on is
        updated or reinstalled, and the first playback attempt would otherwise
        have to boot it inside the resolve deadline and time out.
        """
        try:
            if service_alive(self.profile):
                return
            service_path = os.path.join(self.addon.getAddonInfo('path'), 'service.py')
            xbmc.executebuiltin('RunScript("{}")'.format(service_path.replace('"', '')))
        except Exception:
            pass

    def ensure_service(self):
        state = service_alive(self.profile)
        if state:
            if state.get('version') == VERSION:
                return state
            # A service from an older add-on version is still running. It would
            # not contain the latest display/playback fixes, so terminate it and
            # start the current version instead of silently reusing the old one.
            self._take_over_service(state)
        # Kodi normally starts the bundled service when enabling the add-on. This
        # fallback also handles a just-installed add-on without forcing a restart.
        service_path = os.path.join(self.addon.getAddonInfo('path'), 'service.py')
        xbmc.executebuiltin('RunScript("{}")'.format(service_path.replace('"', '')))
        monitor = xbmc.Monitor()
        for _ in range(32):
            if monitor.waitForAbort(.25):
                break
            state = service_alive(self.profile)
            if state and state.get('version') == VERSION:
                return state
        raise RuntimeError('本机播放服务未启动。请重启 Kodi 后重试，或在插件设置中运行诊断。')

    def _take_over_service(self, state):
        pid = state.get('pid')
        if pid and pid != os.getpid():
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                pass
        with contextlib.suppress(OSError):
            os.remove(os.path.join(self.profile, STATE_FILE))
        time.sleep(0.3)

    def pick_offset(self, series_id, episode_id):
        """Resume position for an episode.

        Like the phone app this resumes straight away so playback starts at
        once.  Only when the user explicitly enables "ask before resuming" is a
        dialog shown -- a modal dialog here otherwise adds a full round trip of
        user interaction before the first frame.
        """
        progress = self.store.episode_progress(series_id, episode_id)
        if self.addon.getSetting('resume') != 'true' or not progress or progress['completed'] or progress['position'] < 5:
            return 0
        if self.addon.getSetting('resume_ask') != 'true':
            return max(0, progress['position'] - 2)
        selected = xbmcgui.Dialog().select('本集已观看到 ' + clock_text(progress['position']), ['继续播放', '从头播放'])
        return None if selected < 0 else (max(0, progress['position'] - 2) if selected == 0 else 0)

    FULLSCREEN_WAIT = 15.0

    def _raise_fullscreen(self, player, seconds=None):
        """Bring the full-screen video window up once a queued playlist starts.

        ``RunPlugin`` + ``Player().play()`` is not a GUI-initiated click, so
        Kodi does not reliably switch to full-screen when the stream opens --
        the video can end up playing behind the grid window (or a dialog that
        just closed), which the user sees as «后台全屏播放，画面停在插件界面».
        Waiting for a real video stream and then firing ``PlayerControl(
        ShowVideo)`` mirrors what Kodi itself does on a GUI-initiated play:
        it is a no-op when full-screen was already engaged, and it never fires
        when playback failed (the error dialog stays visible instead).
        """
        deadline = time.monotonic() + (seconds if seconds is not None else self.FULLSCREEN_WAIT)
        while True:
            try:
                if player.isPlayingVideo():
                    try:
                        if not xbmc.getCondVisibility('Window.IsActive(videofullscreen)'):
                            xbmc.executebuiltin('PlayerControl(ShowVideo)')
                    except Exception:  # noqa: BLE001 - cosmetic, never fatal
                        pass
                    return True
            except Exception:  # noqa: BLE001 - player core vanished mid-poll
                return False
            if time.monotonic() >= deadline:
                return False
            xbmc.sleep(250)

    def queue(self):
        detail = self.details(self.params['series_id'])
        index = int(self.params.get('index', 0))
        if not 0 <= index < len(detail['episodes']):
            raise ValueError('集数超出范围')
        offset = self.pick_offset(detail['series']['id'], detail['episodes'][index])
        if offset is None:
            return
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        playlist.clear()
        for number in range(index, len(detail['episodes'])):
            url, item = self.make_episode(detail, number, queued=True, offset=offset if number == index else 0)
            playlist.add(url, item)
        playlist.unshuffle()
        # IsPlayable=false actions are invoked by Kodi with handle=-1. Keep a
        # defensive directory completion for skins invoking them as directories.
        if self.handle >= 0:
            self.finish(False)
        player = xbmc.Player()
        player.play(playlist)
        xbmc.executebuiltin('PlayerControl(RepeatOff)')
        self._raise_fullscreen(player)

    def play(self):
        detail = self.details(self.params['series_id'])
        episodes = detail['episodes']
        episode_id = self.params['episode_id']
        if episode_id not in episodes:
            detail = self.details(self.params['series_id'], refresh=True)
            episodes = detail['episodes']
        if episode_id not in episodes:
            raise ValueError('该分集已变化，请刷新剧集详情后重试')
        index = episodes.index(episode_id)
        offset = max(0, float(self.params['offset'])) if 'offset' in self.params else self.pick_offset(detail['series']['id'], episode_id)
        if offset is None:
            xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            self.finished = True
            return
        state = self.ensure_service()
        try:
            result = local_request(state, 'resolve', {
                'series': detail['series'], 'episode_id': episode_id, 'number': index + 1,
                'max_quality': self.quality, 'timeout': self.timeout,
                'vertical': bool((detail.get('vertical') or {}).get(episode_id)),
            }, timeout=min(self.timeout * 2 + 10, 4.5))
        except Exception as error:
            self._resolve_failed()
            # The service already translated the upstream refusal into a
            # human-readable message (e.g. the 110001 block). Surface that
            # verbatim instead of a generic "起播超时" so the user knows a
            # retry will not help — and skip the pointless prefetch warm-up.
            message = safe_message(error)
            if not message or message == '本机播放服务响应异常':
                self.prefetch_hongguo([episode_id], limit=1)
                message = '起播超时，请再点一次重试'
            raise RuntimeError(message)
        _, item = self.make_episode(detail, index)
        item.setPath(result['url'])
        item.setMimeType('video/mp4')
        item.setContentLookup(False)
        progress = self.store.episode_progress(detail['series']['id'], episode_id)
        if offset > 0:
            item.setProperty('StartOffset', str(offset))
            duration = float(progress['duration']) if progress else 0.0
            tag = item.getVideoInfoTag()
            if hasattr(tag, 'setResumePoint'):
                tag.setResumePoint(float(offset), duration)
            else:
                item.setProperty('ResumeTime', str(offset))
                item.setProperty('TotalTime', str(duration))
        self.prefetch_hongguo(episodes[index + 1:index + 3], limit=2)
        # 弹幕字幕（设置默认关闭）：把当前集的飞幕转成 ASS 字幕挂到条目上。
        # 上游接口可能限流，失败一律静默跳过，绝不影响正常起播。
        if self.addon.getSetting('danmaku') == 'true':
            try:
                duration_ms = int(progress['duration'] * 1000) if progress and progress.get('duration') else 60000
                items = self.client.danmaku(detail['series']['id'], episode_id,
                                            start_ms=max(0, int(offset * 1000)),
                                            duration_ms=duration_ms)
                if items:
                    path = write_danmaku_ass(items, duration_ms)
                    item.setSubtitles([path])
            except Exception as error:  # noqa: BLE001 - danmaku is best-effort
                self.log('弹幕生成失败（已忽略）：' + safe_message(error))
        xbmcplugin.setResolvedUrl(self.handle, True, item)
        self.finished = True

    def diagnostics(self):
        lines = ['插件版本：' + VERSION, 'Kodi 版本：' + xbmc.getInfoLabel('System.BuildVersion')]
        try:
            state = self.ensure_service()
            health = local_request(state, 'health')
            lines += ['本机播放服务：正常（服务版本 ' + str(state.get('version')) + '）',
                      'AES 组件：' + ('正常' if health.get('crypto') else '不可用，已回退到内置纯 Python 实现，请运行诊断确认')]
            memory = health.get('memory') or {}
            if memory.get('rss'):
                lines.append('内存占用：{:.0f} MB（峰值 {:.0f} MB，软阈值 {:.0f} MB{}）'.format(
                    memory.get('rss', 0) / 1048576.0, memory.get('peak_rss', 0) / 1048576.0,
                    memory.get('soft', 0) / 1048576.0,
                    '，支持主动回收' if memory.get('trim') else '，系统不支持 malloc_trim'))
        except Exception as error:
            lines.append('本机播放服务：' + safe_message(error))
        access = self.access
        lines.append('站源权限：{}（可见 {} / {} 个站源{}{}）'.format(
            access.current.name, len(access.visible_ids()), len(ALL_IDS),
            '，管理员' if access.current.admin else '',
            '' if access.gate_enabled() else '，未启用密码锁'))
        try:
            result = self.client.home(page=1, content_type='short')
            lines.append('官网短剧列表：{} 部'.format(len(result['items'])))
        except Exception as error:
            lines.append('官网短剧列表：' + safe_message(error))
        # Playback endpoints: a refused request answers 110001 or an empty 200
        # body for *any* payload, so probe with a bogus id and see whether the
        # route still complains about the id (alive) or refuses outright.
        try:
            for label, _url, code, alive in self.client.probe_playback_endpoints():
                if alive:
                    state = '可用（探针错误码 {}，接口在正常应答）'.format(code)
                elif code == 'EMPTY':
                    state = '不可用（返回空响应，请求在业务逻辑前就被拒绝，通常是设备参数/签名不匹配）'
                elif code is None:
                    state = '无响应（网络不通或设备时间不准）'
                else:
                    state = '不可用（返回 {}，接口可能已停用或改版）'.format(code)
                lines.append('播放接口·{}：{}'.format(label, state))
        except Exception as error:
            lines.append('播放接口自检：' + safe_message(error))
        # Show current Kodi view mode if a video is playing.
        try:
            payload = {'jsonrpc': '2.0', 'method': 'Player.GetViewMode', 'id': 1}
            resp = json.loads(xbmc.executeJSONRPC(json.dumps(payload)))
            vm = resp.get('result', {})
            mode_names = {'normal': '完整显示', 'stretch4x3': '拉伸4:3',
                          'stretch16x9': '拉伸铺满16:9', 'stretchtofill': '填充全屏',
                          'stretch16x9nonlin': '非线性拉伸16:9', 'original': '原始尺寸',
                          'custom': '自定义'}
            lines.append('当前视频视图：{}（模式 {} zoom={} par={}）'.format(
                mode_names.get(vm.get('viewmode'), '未知'), vm.get('viewmode'),
                vm.get('zoom'), vm.get('pixelratio')))
        except Exception as error:
            lines.append('当前视频视图：未在播放或暂不可用（{}）'.format(safe_message(error)))
        lines += ['', '诊断不会尝试登录或播放视频。', '列表可加载不等于搜索或视频接口一定可用。',
                  '竖屏视频在部分硬解（MediaCodec Surface）设备上无法切换视图，可关闭硬解再试。',
                  '清晰度：{}P；单次读取超时：{} 秒'.format(self.quality, self.timeout),
                  '日志前缀：[plugin.video.hongguo]']
        xbmcgui.Dialog().textviewer('红果插件诊断', '\n'.join(lines))

    def clear_cache(self):
        self.store.clear_cache()
        removed = self.listing.clear()
        xbmcgui.Dialog().notification(NAME, '缓存已清空（含 {} 条列表缓存）'.format(removed), self.icon)
        xbmcgui.Dialog().notification(NAME, '剧集目录缓存已清除', self.icon)

    def backup(self):
        path = self.store.backup()
        xbmcgui.Dialog().notification(NAME, '备份已保存', self.icon)
        xbmcgui.Dialog().ok(NAME, '收藏与观看记录已备份到：\n{}'.format(path))

    def restore(self):
        path = self.store.latest_backup()
        if not path:
            xbmcgui.Dialog().ok(NAME, '没有找到备份文件。可先在“备份收藏与观看记录”中生成。')
            return
        try:
            count = self.store.restore(path)
        except Exception as error:
            xbmcgui.Dialog().ok(NAME, '恢复失败：' + safe_message(error))
            return
        xbmcgui.Dialog().notification(NAME, '已恢复 {} 条记录'.format(count), self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def dispatch(self):
        action = self.params.get('action', 'grid')
        # Warm the playback service while the listing is being built. Without
        # this the very first playback after a Kodi start has to wait for the
        # service to boot and can exceed the resolve deadline.
        if self.folder_action:
            threading.Thread(target=self.warm_service, daemon=True).start()
        routes = {name: getattr(self, name) for name in (
            'root', 'grid', 'catalog', 'catalog_menu', 'browse', 'rank', 'rank_menu',
            'search_menu', 'search', 'open_id',
            'episodes', 'favorites', 'recent', 'bookshelf', 'favorite', 'remove_history', 'info',
            'settings', 'queue', 'play', 'diagnostics', 'clear_cache', 'backup', 'restore',
            'zheng', 'zheng_catalog', 'zheng_search_menu', 'zheng_search', 'zheng_episodes',
            'zheng_play', 'zheng_queue', 'zheng_favorite', 'zheng_remove_history',
            'zheng_manage', 'zheng_unsupported', 'zheng_gate_enable', 'zheng_gate_unlock',
            'zheng_gate_lock', 'zheng_gate_disable', 'zheng_users', 'zheng_user_switch',
            'zheng_user_add')}
        if action not in routes:
            raise ValueError('插件路径无效')
        routes[action]()

    # ------------------------------------------------------------------
    # 真果鉴（多站源）UI
    # ------------------------------------------------------------------
    def zheng(self):
        access = self.access
        self.begin(title='真果鉴（多站源）')
        providers = self.sources.all()
        for provider in providers:
            self.entry(provider.name, 'zheng_catalog', source=provider.id)
        ported = {provider.id for provider in providers}
        for source in access.visible_ids():
            if source in ported or source == 'hongguo':
                # 红果 is the add-on's own catalogue, not a station sub-entry.
                continue
            # A station that is visible but not ported yet still shows up, so
            # the list matches the app 1:1 instead of silently missing.
            self.entry(station_name(source) + '（暂未接入）', 'zheng_unsupported',
                       source=source, folder=False)
        if not providers:
            # A restricted user with no station whitelisted would otherwise get
            # an empty page; explain it and point at the admin instead of
            # leaving the user staring at nothing.
            self.entry('当前用户没有可用的站源，可在站源管理里由管理员勾选',
                       'zheng_manage', folder=True)
        else:
            self.entry('站源管理', 'zheng_manage', folder=True)
        self.finish()

    def zheng_unsupported(self):
        source = self.params.get('source', '')
        raise SourceError('{}站源尚未移植到本插件，请先使用其它站源'.format(station_name(source)))

    # ------------------------------------------------------------------
    # 站源密码锁 / 站源管理 / 用户管理
    # ------------------------------------------------------------------
    def zheng_manage(self):
        """The 站源管理 page: lock state, unlock, users."""
        access = self.access
        self.begin(title='站源管理')
        visible = access.visible_ids()
        self.entry('当前可见站源：{} / {} 个'.format(len(visible), len(ALL_IDS)),
                   'zheng_manage', folder=False)
        self.entry('当前用户：{}'.format(access.current.name), 'zheng_users')
        # The gate has four states, exactly like the app.
        if not access.gate_enabled() and not access.gate_off():
            self.entry('启用站源密码锁（隐藏敏感站源）', 'zheng_gate_enable', folder=False)
            self.entry('不使用密码，显示全部站源', 'zheng_gate_disable', folder=False)
        elif not access.gate_enabled() and access.gate_off():
            self.entry('当前未使用密码，已显示全部站源', 'zheng_manage', folder=False)
            self.entry('重新设置密码以隐藏敏感站源', 'zheng_gate_enable', folder=False)
        elif access.gate_enabled() and not access.sources_unlocked():
            self.entry('解锁隐藏站源…', 'zheng_gate_unlock', folder=False)
        else:
            self.entry('隐藏的站源已解锁（重启后恢复隐藏）', 'zheng_manage', folder=False)
            self.entry('重新锁定', 'zheng_gate_lock', folder=False)
            self.entry('关闭密码功能（显示全部站源）', 'zheng_gate_disable', folder=False)
        for source in visible:
            provider = None
            for candidate in self.sources.all():
                if candidate.id == source:
                    provider = candidate
            label = station_name(source) + ('' if provider else '（暂未接入）')
            self.entry(label, 'zheng_catalog' if provider else 'zheng_unsupported', source=source)
        self.finish()

    @staticmethod
    def ask_text(heading, hidden=False):
        """One-line keyboard prompt. Returns None when the user cancels."""
        keyboard = xbmc.Keyboard('', heading)
        if hidden:
            # Not every Kodi build exposes hidden input; a visible password is
            # better than refusing to accept one at all.
            with contextlib.suppress(AttributeError, TypeError):
                keyboard.setHiddenInput(True)
        keyboard.doModal()
        if not keyboard.isConfirmed():
            return None
        return keyboard.getText().strip()

    def zheng_gate_enable(self):
        access = self.bind_live_session()
        access.require_admin()
        pin = self.ask_text('设置站源密码（3 至 12 位数字）', hidden=True)
        if pin is None:
            return
        again = self.ask_text('再次输入密码', hidden=True)
        if again is None:
            return
        if pin != again:
            raise GateError('两次输入的密码不一致')
        access.enable_gate(pin)
        xbmcgui.Dialog().notification(NAME, '密码锁已启用，隐藏站源已解锁', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_gate_unlock(self):
        access = self.bind_live_session()
        pin = self.ask_text('输入站源密码', hidden=True)
        if pin is None:
            return
        access.unlock(pin)
        xbmcgui.Dialog().notification(NAME, '已解锁隐藏站源', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_gate_lock(self):
        self.access.lock()
        xbmcgui.Dialog().notification(NAME, '已重新隐藏敏感站源', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_gate_disable(self):
        access = self.bind_live_session()
        access.require_admin()
        if xbmcgui.Dialog().yesno(NAME, '关闭密码功能后，全部站源都会显示。确定继续？') != 1:
            return
        access.disable_gate()
        xbmcgui.Dialog().notification(NAME, '已关闭密码功能', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_users(self):
        access = self.access
        self.begin(title='用户管理')
        for user in access.users:
            suffix = ' · 管理员' if user.admin else ''
            if not user.admin:
                names = [station_name(item) for item in user.sources]
                suffix = ' · ' + ('/'.join(names) if names else '未开放站源')
            if user.protected:
                suffix += ' · 已设密码'
            if user.id == access.active:
                suffix += ' · 当前'
            self.entry(user.name + suffix, 'zheng_user_switch', user=user.id)
        if access.is_admin():
            self.entry('添加用户', 'zheng_user_add', folder=False)
        self.finish()

    def zheng_user_switch(self):
        access = self.bind_live_session()
        identifier = self.params['user']
        target = next((user for user in access.users if user.id == identifier), None)
        if target is None:
            raise GateError('用户不存在')
        pin = ''
        if target.protected:
            value = self.ask_text('输入 {} 的密码'.format(target.name), hidden=True)
            if value is None:
                return
            pin = value
        access.switch_user(identifier, pin)
        xbmcgui.Dialog().notification(NAME, '已切换到 ' + target.name, self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_user_add(self):
        access = self.bind_live_session()
        name = self.ask_text('输入用户名')
        if not name:
            return
        options = [station_name(item) for item in ALL_IDS]
        preselect = [index for index, item in enumerate(ALL_IDS)
                     if access.allows_source(item)]
        selected = xbmcgui.Dialog().multiselect('勾选该用户可访问的站源', options,
                                                preselect=preselect)
        if selected is None:
            return
        sources = [ALL_IDS[index] for index in selected if 0 <= index < len(ALL_IDS)]
        pin = self.ask_text('设置该用户的登录密码（至少 6 位，可留空）', hidden=True)
        if pin is None:
            return
        access.add_user(name, sources, pin=pin)
        xbmcgui.Dialog().notification(NAME, '已添加用户 ' + name, self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_catalog(self):
        source = self.params['source']
        provider = self.sources.get(source)
        category = self.params.get('category')
        if not category:
            cats = provider.categories()
            if len(cats) == 1:
                category = cats[0]['id']
            else:
                self.begin(title=provider.name)
                for c in cats:
                    self.entry(c['name'], 'zheng_catalog', source=source, category=c['id'])
                    # A station whose first request for a category is slow
                    # (青空: ~60 s) is warmed now, while the user is still
                    # choosing, so the category is usually ready on arrival.
                    self.background(self._warm_page, source, c['id'], 1)
                self.entry('搜索', 'zheng_search_menu', source=source)
                self.finish()
                return
        page = max(1, min(100000, int(self.params.get('page', 1))))
        refresh = self.params.get('refresh') == '1'
        self.begin(title='{} · {}'.format(provider.name, category))
        self.entry('↻ 刷新本页', 'zheng_catalog', source=source,
                   category=category, page=page, refresh=1)
        if page == 1:
            self.entry('搜索', 'zheng_search_menu', source=source)
        key = '{}|{}|{}'.format(source, category, page)
        result = self.cached_call('home', key, 0 if refresh else self.listing_ttl,
                                  lambda: provider.home(page=page, category=category))
        items = result['items'] if result else []
        for card in items:
            card['id'] = source + ':' + card['id']
            card['source'] = source
            self.add_card(card)
        if result and result.get('has_more'):
            self.entry('下一页 →', 'zheng_catalog', source=source, category=category, page=page + 1)
            # Warm up the next page while the user is still browsing this one.
            self.background(self._warm_page, source, category, page + 1)
        if not items:
            # A cold station (青空 takes ~60 s on its first category request)
            # lands here while its background producer is still running.  Say
            # so, and make the entry re-run the same page so the refresh is one
            # click rather than a manual re-entry.
            self.entry('内容仍在后台加载，点此刷新', 'zheng_catalog', source=source,
                       category=category, page=page, refresh=1)
            if not refresh:
                xbmcgui.Dialog().notification(NAME, '该分类正在加载，稍候自动刷新', self.icon)
        self.finish()

    def _warm_page(self, source, category, page):
        """Warm a category listing through the long-lived service.

        The plug-in process exits as soon as the directory is rendered, so a
        thread started here would be killed mid-request.  The service survives,
        which is what makes a slow station's first page actually get cached.
        """
        key = '{}|{}|{}'.format(source, category, page)
        if self.listing.load('home', key, self.listing_ttl) is not None:
            return
        try:
            state = self.ensure_service()
            local_request(state, 'warm', {'source': source, 'category': category,
                                          'page': page}, timeout=3)
        except Exception:
            # Fall back to an in-process fetch; it may be cut short, but a
            # station that answers within the UI deadline still lands.
            try:
                provider = self.sources.get(source)
                self.listing.save('home', key, provider.home(page=page, category=category))
            except Exception:
                pass

    def zheng_search_menu(self):
        source = self.params['source']
        provider = self.sources.get(source)
        self.begin(title='搜索{}'.format(provider.name))
        self.entry('输入关键词…', 'zheng_search', source=source)
        for keyword in self.store.searches('source:' + source):
            self.entry(keyword, 'zheng_search', source=source, keyword=keyword)
        self.finish()

    def zheng_search(self):
        source = self.params['source']
        provider = self.sources.get(source)
        keyword = self.params.get('keyword', '').strip()
        if not keyword:
            keyboard = xbmc.Keyboard('', '输入剧名或关键词')
            keyboard.doModal()
            if not keyboard.isConfirmed():
                return self.finish(False)
            keyword = keyboard.getText().strip()
        if not keyword:
            return self.finish(False)
        page = max(1, min(100000, int(self.params.get('page', 1))))
        self.store.remember_search(keyword, 'source:' + source)
        self.begin(title='{} · {}'.format(provider.name, keyword))
        key = '{}|{}|{}'.format(source, keyword, page)
        result = self.cached_call('search', key, self.listing_ttl,
                                  lambda: provider.search(keyword, page=page))
        items = result['items'] if result else []
        for card in items:
            card['id'] = source + ':' + card['id']
            card['source'] = source
            self.add_card(card)
        if result and result.get('has_more'):
            self.entry('下一页 →', 'zheng_search', source=source, keyword=keyword, page=page + 1)
        if not items:
            self.entry('没有找到内容，点此重新搜索', 'zheng_search_menu', folder=False, source=source)
        self.finish()

    def zheng_detail(self, composite, refresh=False):
        if ':' not in composite:
            raise SourceError('剧集编号无效')
        source, sid = composite.split(':', 1)
        # The access check must run before any cache lookup: a station that is
        # hidden or not granted to this user must never expose metadata that was
        # cached while it was still visible.
        provider = self.sources.get(source)
        if not refresh:
            cached = self.store.detail(composite)
            if cached is not None:
                return cached
        detail = self.cached_call('detail', composite, 0 if refresh else self.listing_ttl,
                                  lambda: provider.detail(sid))
        if not detail or not detail.get('episodes'):
            raise SourceError('剧集详情仍在后台加载，请稍候重试')
        detail['series']['id'] = composite
        detail['series']['source'] = source
        self.store.cache_detail(detail)
        return detail

    def zheng_episodes(self):
        composite = self.params['series_id']
        source = composite.split(':', 1)[0]
        provider = self.sources.get(source)
        detail = self.zheng_detail(composite, refresh=self.params.get('refresh') == '1')
        series, episodes = detail['series'], detail['episodes']
        self.begin('episodes', '{} · {} 集'.format(series['title'], len(episodes)))
        if 'start' not in self.params:
            self.entry('从第一集连续播放', 'zheng_queue', folder=False, source=source,
                       series_id=composite, index=0,
                       plot='从第 1 集开始连续播放，播完自动进入下一集。')
            self.entry('取消收藏本剧' if self.store.is_favorite(composite) else '收藏本剧',
                       'zheng_favorite', folder=False, source=source, series_id=composite)
            if series.get('description'):
                self.entry('剧情简介', 'info', folder=False, series_id=composite,
                           plot=series.get('description', ''))
        for index, ep in enumerate(episodes):
            url, item = self.make_source_episode(provider, series, ep, index)
            xbmcplugin.addDirectoryItem(self.handle, url, item, isFolder=False)
        self.finish()
        # Resolve the first episodes now so pressing play starts at once.
        self.prefetch_streams(source, episodes[:3], limit=3)

    def make_source_episode(self, provider, series, ep, index, queued=False):
        number = ep.get('number', index + 1)
        item = xbmcgui.ListItem(label='第 {:02d} 集'.format(number))
        item.setProperty('IsPlayable', 'true')
        item.setProperty('ForceResolvePlugin', 'true')
        item.setContentLookup(False)
        item.setArt({'thumb': series.get('cover') or self.icon, 'poster': series.get('cover') or self.icon,
                     'icon': self.icon})
        progress = self.store.episode_progress(series['id'], str(ep['id']))
        info = {'title': '{} · 第 {} 集'.format(series['title'], number),
                'tvshowtitle': series['title'], 'season': 1, 'episode': number,
                'mediatype': 'episode', 'plot': series.get('description', ''),
                'playcount': 1 if progress and progress['completed'] else 0}
        if progress and progress['duration'] > 0:
            info['duration'] = int(progress['duration'])
        video_info(item, info)
        item.addContextMenuItems([
            ('从此集连续播放', 'RunPlugin({})'.format(plugin_url(
                'zheng_queue', source=provider.id, series_id=series['id'], index=index))),
            ('收藏 / 取消收藏本剧', 'RunPlugin({})'.format(plugin_url(
                'zheng_favorite', source=provider.id, series_id=series['id']))),
        ])
        url = plugin_url('zheng_play', source=provider.id, series_id=series['id'],
                         episode_id=str(ep['id']), index=index, queued=1 if queued else None)
        return url, item

    def zheng_queue(self):
        composite = self.params['series_id']
        source = composite.split(':', 1)[0]
        provider = self.sources.get(source)
        detail = self.zheng_detail(composite)
        episodes = detail['episodes']
        index = int(self.params.get('index', 0))
        if not 0 <= index < len(episodes):
            raise ValueError('集数超出范围')
        playlist = xbmc.PlayList(xbmc.PLAYLIST_VIDEO)
        playlist.clear()
        for number in range(index, len(episodes)):
            url, item = self.make_source_episode(provider, detail['series'], episodes[number], number, queued=True)
            playlist.add(url, item)
        playlist.unshuffle()
        if self.handle >= 0:
            self.finish(False)
        player = xbmc.Player()
        player.play(playlist)
        xbmc.executebuiltin('PlayerControl(RepeatOff)')
        self._raise_fullscreen(player)

    def zheng_play(self):
        composite = self.params['series_id']
        source = composite.split(':', 1)[0]
        detail = self.zheng_detail(composite)
        episodes = detail['episodes']
        episode_id = self.params['episode_id']
        index = next((i for i, ep in enumerate(episodes) if str(ep['id']) == episode_id), None)
        if index is None:
            raise ValueError('该分集已变化，请刷新剧集详情后重试')
        ep = episodes[index]
        state = self.ensure_service()
        try:
            result = local_request(state, 'resolve', {
                'source': source, 'series': detail['series'], 'episode_id': episode_id,
                'episode': ep, 'number': index + 1,
                'max_quality': self.quality, 'timeout': self.timeout,
            }, timeout=RESOLVE_DEADLINE)
        except Exception as error:
            # Kodi waits for exactly one answer; without it the script is killed
            # and the video ends up "playing in the background". Answer now.
            self._resolve_failed()
            message = safe_message(error)
            # A permission refusal (or a permanently dead station) is decided
            # by the service and must reach the user verbatim. Only a genuine
            # timeout is worth warming up and retrying, because prefetching a
            # station this user may not open would be refused as well.
            if '权限' in message or '站源' in message:
                raise RuntimeError(message)
            self.prefetch_streams(source, [ep], limit=1)
            raise RuntimeError('起播超时，已预热该集，请再点一次即可秒播')
        _, item = self.make_source_episode(self.sources.get(source), detail['series'], ep, index)
        item.setPath(result['url'])
        self.apply_stream_type(item, result)
        xbmcplugin.setResolvedUrl(self.handle, True, item)
        self.finished = True
        if index + 1 < len(episodes):
            self.prefetch_streams(source, episodes[index + 1:index + 3], limit=2)

    def _resolve_failed(self):
        if self.handle >= 0 and not self.finished:
            with contextlib.suppress(Exception):
                xbmcplugin.setResolvedUrl(self.handle, False, xbmcgui.ListItem())
            self.finished = True

    def zheng_favorite(self):
        composite = self.params['series_id']
        if self.store.is_favorite(composite):
            card = next(card for card in self.store.favorites() if card['id'] == composite)
        else:
            card = self.zheng_detail(composite)['series']
        added = self.store.toggle_favorite(card)
        xbmcgui.Dialog().notification(NAME, '已收藏' if added else '已取消收藏', self.icon)
        xbmc.executebuiltin('Container.Refresh')

    def zheng_remove_history(self):
        self.store.remove_history(self.params['series_id'])
        xbmc.executebuiltin('Container.Refresh')


def run():
    app = None
    try:
        app = App(sys.argv)
        app.dispatch()
    except Exception as error:
        # Never print traceback locals, temporary playback URLs or signed requests.
        xbmc.log('[{}] action failed: {}: {}'.format(ADDON_ID, type(error).__name__, safe_message(error)),
                 xbmc.LOGERROR)
        if app is not None:
            if app.params.get('action') in ('play', 'zheng_play') and app.handle >= 0 and not app.finished:
                if app.params.get('queued') == '1':
                    with contextlib.suppress(Exception):
                        xbmc.Player().stop()
                with contextlib.suppress(Exception):
                    xbmcplugin.setResolvedUrl(app.handle, False, xbmcgui.ListItem())
                app.finished = True
            elif app.folder_action:
                app.finish(False)
        with contextlib.suppress(Exception):
            xbmcgui.Dialog().ok(NAME, safe_message(error))
