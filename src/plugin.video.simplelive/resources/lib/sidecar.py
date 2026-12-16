# -*- coding: utf-8 -*-
"""Bridge between the Kodi addon and the compiled Dart sidecar.

The sidecar (simple-live-sidecar) wraps `simple_live_core` and speaks JSON over
stdout. It is a separate process because the site implementations need a real
JavaScript engine (Douyu fetches and evaluates a signing script at runtime;
Douyin ships a ~600 KB obfuscated webmssdk blob), which is not practical to
reimplement in Python.

Design notes
------------
* Every call is a short-lived process. Startup is ~3 s for the first call and
  similar after, which is acceptable for a TV browsing UI. Calls are serialised
  behind a lock because the sidecar is not designed for concurrent invocations.
* The JSON config file (cookies) lives in the addon profile dir, never in the
  (read-only) addon dir.
* Failures are surfaced as SidecarError with the stderr tail, so the UI can show
  something actionable instead of a blank list.
"""

import json
import os
import platform
import struct
import subprocess
import sys
import threading
import time

import xbmc
import xbmcaddon
import xbmcvfs

ADDON = xbmcaddon.Addon()
ADDON_ID = ADDON.getAddonInfo('id')

_LOCK = threading.Lock()
_CACHED_BIN = None

# The sidecar is slow-ish to start; give it room for slow sites/network.
DEFAULT_TIMEOUT = 90


class SidecarError(Exception):
    """Raised when the sidecar is missing, crashes, or returns ok=false."""


def addon_path():
    return xbmcvfs.translatePath(ADDON.getAddonInfo('path'))


def profile_path():
    path = xbmcvfs.translatePath(ADDON.getAddonInfo('profile'))
    if not os.path.isdir(path):
        try:
            os.makedirs(path)
        except OSError:
            pass
    return path


def log(message, level=xbmc.LOGINFO):
    xbmc.log('[{}] {}'.format(ADDON_ID, message), level)


def _exe_name():
    return 'simple-live-sidecar.exe' if os.name == 'nt' else 'simple-live-sidecar'


def _userland_is_32bit():
    """True when the OS userland only runs 32-bit binaries.

    `platform.machine()` reports the KERNEL architecture, which on some
    CoreELEC builds (21.3 forbidxy: aarch64 kernel + armhf userland) does not
    match the ABI of the running process. Kodi's Python has the same pointer
    size as the userland it lives in, so that alone is a reliable signal.
    The loader check is a second opinion for exotic setups where a 64-bit
    interpreter somehow runs in a 32-bit world.
    """
    if struct.calcsize('P') == 4:
        return True
    return (os.path.exists('/lib/ld-linux-armhf.so.3')
            and not os.path.exists('/lib/ld-linux-aarch64.so.1'))


def _arch_tag():
    """Map the running platform to the subdirectory used for the binary."""
    machine = platform.machine().lower()
    if os.name == 'nt':
        return 'windows-x86_64' if ('64' in machine or 'amd64' in machine) else 'windows-x86'
    if sys.platform == 'darwin':
        return 'osx-arm64' if machine in ('arm64', 'aarch64') else 'osx-x86_64'
    if 'aarch64' in machine or 'arm64' in machine:
        # 64-bit kernel does not imply 64-bit userland; a 64-bit sidecar on a
        # 32-bit userland dies with "cannot execute: required file not found".
        if _userland_is_32bit():
            return 'linux-armv7'
        return 'linux-aarch64'
    if machine.startswith('arm'):
        return 'linux-armv7'
    return 'linux-x86_64'


def sidecar_path():
    """Locate the sidecar executable.

    Layout: resources/bin/<arch>/<name>. A flat resources/bin/<name> is also
    accepted so that a single-platform build can be dropped in directly.
    """
    global _CACHED_BIN
    if _CACHED_BIN and os.path.isfile(_CACHED_BIN):
        return _CACHED_BIN

    bin_dir = os.path.join(addon_path(), 'resources', 'bin')
    name = _exe_name()
    candidates = [
        os.path.join(bin_dir, _arch_tag(), name),
        os.path.join(bin_dir, name),
    ]
    # Fall back to any arch dir that happens to contain the binary, which keeps
    # things working if the arch detection is wrong on an unusual device.
    if os.path.isdir(bin_dir):
        for entry in sorted(os.listdir(bin_dir)):
            sub = os.path.join(bin_dir, entry)
            if os.path.isdir(sub):
                candidates.append(os.path.join(sub, name))

    for path in candidates:
        if os.path.isfile(path):
            # On POSIX the binary must be executable or Kodi cannot spawn it
            # (the zip upload/copy does not preserve the +x bit, which used to
            # surface as "无法启动解析程序" on Linux/CoreELEC). Fix it once here
            # rather than relying on the deploy step every time.
            if os.name != 'nt':
                mode = os.stat(path).st_mode
                if not (mode & 0o111):
                    try:
                        os.chmod(path, mode | 0o755)
                        log('made sidecar executable: {}'.format(path),
                            xbmc.LOGINFO)
                    except OSError as exc:
                        log('could not chmod sidecar {}: {}'.format(path, exc),
                            xbmc.LOGWARNING)
            _CACHED_BIN = path
            return path
    return None


def _config_path():
    return os.path.join(profile_path(), 'sidecar-config.json')


def _write_config():
    """Materialise the cookie config the sidecar reads."""
    cookies = {}
    for site in ('bilibili', 'douyu', 'douyin', 'kuaishou'):
        value = ADDON.getSetting('cookie_{}'.format(site))
        if value and value.strip():
            cookies[site] = value.strip()
    path = _config_path()
    try:
        with open(path, 'w') as handle:
            json.dump({'cookies': cookies}, handle)
    except OSError as exc:
        log('could not write sidecar config: {}'.format(exc), xbmc.LOGWARNING)
        return None
    return path


def call(*args, **kwargs):
    """Run the sidecar and return the parsed `data` object.

    Raises SidecarError on any failure.
    """
    timeout = kwargs.pop('timeout', DEFAULT_TIMEOUT)
    binary = sidecar_path()
    if not binary:
        raise SidecarError(
            '未找到解析程序（resources/bin/{}）。请重新安装插件。'.format(_exe_name()))

    cmd = [binary] + [str(a) for a in args]
    config = _write_config()
    if config:
        cmd += ['--config', config]

    # Ensure the bundled runtime DLLs are found next to the executable.
    env = os.environ.copy()
    bin_dir = os.path.dirname(binary)
    env['PATH'] = bin_dir + os.pathsep + env.get('PATH', '')

    popen_kwargs = {
        'stdout': subprocess.PIPE,
        'stderr': subprocess.PIPE,
        'env': env,
        'cwd': bin_dir,
    }
    if os.name == 'nt':
        # Avoid a console window flashing up on Windows.
        try:
            startupinfo = subprocess.STARTUPINFO()
            startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            startupinfo.wShowWindow = subprocess.SW_HIDE
            popen_kwargs['startupinfo'] = startupinfo
        except Exception:
            pass
        popen_kwargs['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)
    else:
        popen_kwargs['close_fds'] = True

    started = time.time()
    with _LOCK:
        try:
            proc = subprocess.Popen(cmd, **popen_kwargs)
            try:
                out, err = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise SidecarError('解析超时（{} 秒），请重试。'.format(timeout))
        except OSError as exc:
            raise SidecarError('无法启动解析程序：{}'.format(exc))

    stdout = out.decode('utf-8', 'replace').strip()
    stderr = err.decode('utf-8', 'replace').strip()
    elapsed = time.time() - started

    if not stdout:
        raise SidecarError('解析程序没有输出。{}'.format(stderr[-300:]))

    # The sidecar prints exactly one JSON line, but be forgiving.
    payload = None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith('{'):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                continue
    if payload is None:
        raise SidecarError('解析程序输出无法识别：{}'.format(stdout[-300:]))

    if not payload.get('ok'):
        raise SidecarError(str(payload.get('error') or '未知错误'))

    log('{} -> ok in {:.1f}s'.format(' '.join(str(a) for a in args), elapsed),
        xbmc.LOGDEBUG)
    return payload.get('data')


# -- convenience wrappers ---------------------------------------------------

def sites():
    return call('sites')['sites']


# The category tree changes rarely (it is the platform's fixed genre list) and it
# is large: Douyu returns 500+ nodes in one response, taking ~3s because that call
# is a live HTTP request to the platform. Measured: the sidecar's own startup is
# only ~0.3s, so essentially all of the wait is the network round trip.
#
# Two caches are therefore useful:
#   * in-process, which covers walking several levels inside one wall window
#   * on-disk, which covers a FRESH plugin invocation -- and each level used to be
#     its own invocation, so without this every re-entry paid the 3s again
_CATEGORY_CACHE = {}
_CATEGORY_CACHE_TTL = 300.0

# The genre list is effectively static; a day is conservative.
_CATEGORY_DISK_TTL = 86400.0


# Category room listings: stepping back/forward between categories inside the
# wall used to re-fetch each level (~3 s). Cache them briefly so navigation
# within a session is instant. Five minutes is plenty -- the lists are not
# time-critical.
_CATEGORY_ROOMS_CACHE = {}
_CATEGORY_ROOMS_TTL = 300.0


def _category_cache_path(site):
    return os.path.join(profile_path(), 'categories-{}.json'.format(site))


def _read_disk_cache(site):
    """Return a cached tree from disk, or None when absent/expired/corrupt."""
    path = _category_cache_path(site)
    try:
        if not os.path.exists(path):
            return None
        if (time.time() - os.path.getmtime(path)) > _CATEGORY_DISK_TTL:
            return None
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        tree = payload.get('categories') if isinstance(payload, dict) else None
        if isinstance(tree, list) and tree:
            return tree
    except Exception:  # noqa: BLE001 - a bad cache must never break browsing
        pass
    return None


def _write_disk_cache(site, tree):
    path = _category_cache_path(site)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump({'categories': tree, 'saved': time.time()}, handle)
        if os.path.exists(path):
            os.remove(path)
        os.rename(tmp, path)
    except OSError as exc:
        log('could not cache categories for {}: {}'.format(site, exc),
            xbmc.LOGDEBUG)


def categories(site, refresh=False, allow_disk=True):
    """Return the platform's category tree, cached.

    Checks memory first (instant), then disk (instant, survives a new plugin
    invocation), then the network (~3s).
    """
    now = time.time()
    if not refresh:
        hit = _CATEGORY_CACHE.get(site)
        if hit and (now - hit[0]) < _CATEGORY_CACHE_TTL:
            log('categories({}) -> memory cache'.format(site), xbmc.LOGDEBUG)
            return hit[1]
        if allow_disk:
            tree = _read_disk_cache(site)
            if tree is not None:
                log('categories({}) -> disk cache ({} nodes)'.format(
                    site, len(tree)), xbmc.LOGDEBUG)
                _CATEGORY_CACHE[site] = (now, tree)
                return tree

    started = time.time()
    tree = call('categories', site)['categories']
    log('categories({}) -> network in {:.2f}s ({} nodes)'.format(
        site, time.time() - started, len(tree)), xbmc.LOGDEBUG)
    _CATEGORY_CACHE[site] = (now, tree)
    if allow_disk:
        _write_disk_cache(site, tree)
    return tree


def clear_category_cache(site=None, disk=False):
    """Drop cached category trees (used by the wall's refresh action)."""
    if site is None:
        _CATEGORY_CACHE.clear()
    else:
        _CATEGORY_CACHE.pop(site, None)
    if not disk:
        return
    # Without a site, clear every on-disk tree by removing the files that match
    # the naming scheme rather than guessing the platform list.
    try:
        directory = profile_path()
        if site:
            targets = [_category_cache_path(site)]
        else:
            targets = [os.path.join(directory, name)
                       for name in os.listdir(directory)
                       if name.startswith('categories-') and name.endswith('.json')]
        for path in targets:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


# The hot list changes only every minute or two; re-fetching it (a ~3 s network
# call) on every tab switch and every reopen of the wall is the single biggest
# source of "the add-on feels slow". A short-lived cache makes those repeat
# visits instant. Two layers, exactly like the category cache:
#   * in-process (one window's lifetime): covers tab switches inside the wall
#   * on-disk: covers reopening the wall (a fresh plugin invocation), which
#     previously paid the full 3 s again
# Stale data here is harmless: the wall's 菜单 -> 刷新本页 drops both caches.
_RECOMMEND_CACHE = {}
_RECOMMEND_CACHE_TTL = 120.0
_RECOMMEND_DISK_TTL = 180.0


def _recommend_cache_path(site, page):
    return os.path.join(profile_path(),
                        'recommend-{}-{}.json'.format(site, page))


def _read_recommend_disk(site, page):
    path = _recommend_cache_path(site, page)
    try:
        if not os.path.exists(path):
            return None
        if (time.time() - os.path.getmtime(path)) > _RECOMMEND_DISK_TTL:
            return None
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        rooms = payload.get('rooms') if isinstance(payload, dict) else None
        if isinstance(rooms, list) and rooms:
            return rooms
    except Exception:  # noqa: BLE001 - a bad cache must never break browsing
        pass
    return None


def _write_recommend_disk(site, page, rooms):
    path = _recommend_cache_path(site, page)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump({'rooms': rooms, 'saved': time.time()}, handle)
        if os.path.exists(path):
            os.remove(path)
        os.rename(tmp, path)
    except OSError as exc:
        log('could not cache recommend for {}/{}: {}'.format(site, page, exc),
            xbmc.LOGDEBUG)


def recommend(site, page=1, refresh=False):
    """Return the platform's hot list, cached.

    Memory first (instant, covers tab switches), then disk (instant, covers a
    fresh plugin invocation), then the network (~3 s).
    """
    if page != 1:
        # Pages beyond the first are not worth caching: they are only reached by
        # scrolling deep, which already implies a willing wait.
        return call('recommend', site, page)['rooms']

    now = time.time()
    if not refresh:
        hit = _RECOMMEND_CACHE.get(site)
        if hit and (now - hit[0]) < _RECOMMEND_CACHE_TTL:
            log('recommend({}) -> memory cache'.format(site), xbmc.LOGDEBUG)
            return hit[1]
        rooms = _read_recommend_disk(site, page)
        if rooms is not None:
            log('recommend({}) -> disk cache ({} rooms)'.format(
                site, len(rooms)), xbmc.LOGDEBUG)
            _RECOMMEND_CACHE[site] = (now, rooms)
            return rooms

    started = time.time()
    rooms = call('recommend', site, page)['rooms']
    log('recommend({}) -> network in {:.2f}s ({} rooms)'.format(
        site, time.time() - started, len(rooms)), xbmc.LOGDEBUG)
    _RECOMMEND_CACHE[site] = (now, rooms)
    _write_recommend_disk(site, page, rooms)
    return rooms


def clear_recommend_cache(site=None, disk=False):
    """Drop cached hot lists (used by the wall's refresh action)."""
    if site is None:
        _RECOMMEND_CACHE.clear()
    else:
        _RECOMMEND_CACHE.pop(site, None)
    if not disk:
        return
    try:
        directory = profile_path()
        if site:
            targets = [_recommend_cache_path(site, 1)]
        else:
            targets = [os.path.join(directory, name)
                       for name in os.listdir(directory)
                       if name.startswith('recommend-') and name.endswith('.json')]
        for path in targets:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
    except OSError:
        pass


def category_rooms(site, sub_id, page=1, parent_id=None):
    """List rooms in a sub-category.

    `parent_id` is required by some platforms: Kuaishou's implementation parses it
    as a number and throws unless it is 1..8, because it selects between the
    gameboard and non-gameboard endpoints from it. Omitting it makes every
    Kuaishou category fail.

    Results are cached (memory + disk, 5 min) so stepping back/forward between
    categories inside the wall does not re-pay the ~3 s network call each time.
    """
    cache_key = (site, str(sub_id), str(parent_id), page)

    now = time.time()
    hit = _CATEGORY_ROOMS_CACHE.get(cache_key)
    if hit and (now - hit[0]) < _CATEGORY_ROOMS_TTL:
        log('category_rooms({}/{}) -> memory cache'.format(site, sub_id),
            xbmc.LOGDEBUG)
        return hit[1]

    args = ['category', site, sub_id, page]
    if parent_id is not None and str(parent_id) != '':
        args.append(parent_id)
    rooms = call(*args)['rooms']

    _CATEGORY_ROOMS_CACHE[cache_key] = (now, rooms)
    log('category_rooms({}/{}) -> network ({} rooms)'.format(
        site, sub_id, len(rooms)), xbmc.LOGDEBUG)
    return rooms


def detail(site, room_id):
    return call('detail', site, room_id)['detail']


def qualities(site, room_id):
    return call('qualities', site, room_id)['qualities']


# Resolving the play URLs for a room is a ~3 s network call, and it happens TWICE
# today: once in `tiers` (which resolves every tier to discover what they really
# deliver) and again in `play_urls` when the user actually picks one. The two run
# in different plugin invocations, so the work cannot be shared -- except by
# handing the URLs `tiers` already fetched to `play_urls`. That is what this cache
# does: `tiers` records the resolved URL per (room, tier), and `play_urls` reuses
# it when present. Picking a quality therefore costs zero extra network time instead
# of another 3 s. The room id is part of the key because the same tier index means
# nothing across rooms.
_TIERS_URL_CACHE = {}
_TIERS_URL_TTL = 120.0


def _tier_url_cache_path(site, room_id):
    return os.path.join(profile_path(), 'tierurls-{}-{}.json'.format(site, room_id))


def _read_tier_url_disk(site, room_id):
    path = _tier_url_cache_path(site, room_id)
    try:
        if not os.path.exists(path):
            return None
        if (time.time() - os.path.getmtime(path)) > _TIERS_URL_TTL:
            return None
        with open(path, 'r', encoding='utf-8') as handle:
            payload = json.load(handle)
        mapping = payload.get('urls') if isinstance(payload, dict) else None
        if isinstance(mapping, dict) and mapping:
            return mapping
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_tier_url_disk(site, room_id, mapping):
    path = _tier_url_cache_path(site, room_id)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as handle:
            json.dump({'urls': mapping, 'saved': time.time()}, handle)
        if os.path.exists(path):
            os.remove(path)
        os.rename(tmp, path)
    except OSError as exc:
        log('could not cache tier urls for {}/{}: {}'.format(
            site, room_id, exc), xbmc.LOGDEBUG)


def tiers(site, room_id):
    """Resolve every quality tier and report what each ACTUALLY maps to.

    Platforms advertise tiers that are sometimes identical in practice (Douyu
    returns one 4000 kbps stream for 原画2K60, 蓝光8M and 蓝光4M alike), so the
    picker uses this to avoid offering three names for one stream.

    As a side effect this records, in memory and on disk, the FIRST resolved URL
    for each tier index. `play_urls` reuses that so the user does not pay a second
    ~3 s resolve when they actually pick a quality.
    """
    payload = call('tiers', site, room_id)
    resolved = payload.get('tiers') or []

    mapping = {}
    for tier in resolved:
        index = tier.get('index')
        # The sidecar returns a list under 'urls' (pick the first CDN line);
        # tolerate a stray single 'url' key too, for older binaries.
        urls = tier.get('urls') or ([tier['url']] if tier.get('url') else None)
        url = urls[0] if urls else None
        if index is not None and url and index not in mapping:
            mapping[index] = url

    if mapping:
        _TIERS_URL_CACHE[(site, str(room_id))] = (time.time(), mapping)
        _write_tier_url_disk(site, room_id, mapping)

    return resolved


def play_urls(site, room_id, quality_index=None):
    """Resolve play URLs for a room/quality.

    If `tiers` already resolved this exact tier in the last couple of minutes,
    reuse that URL and skip the network call entirely -- choosing a quality then
    costs nothing extra. Otherwise fall back to the sidecar.
    """
    key = (site, str(room_id))
    if quality_index is not None:
        now = time.time()
        hit = _TIERS_URL_CACHE.get(key)
        if hit and (now - hit[0]) < _TIERS_URL_TTL \
                and quality_index in hit[1]:
            url = hit[1][quality_index]
            log('play_urls({}/{}) -> tier cache'.format(site, room_id),
                xbmc.LOGDEBUG)
            return {'urls': [url]}
        disk = _read_tier_url_disk(site, room_id)
        if disk and quality_index in disk:
            url = disk[quality_index]
            log('play_urls({}/{}) -> tier disk cache'.format(site, room_id),
                xbmc.LOGDEBUG)
            _TIERS_URL_CACHE[key] = (now, disk)
            return {'urls': [url]}

    args = ['playurls', site, room_id]
    if quality_index is not None:
        args.append(quality_index)
    return call(*args)


def search(site, keyword, page=1):
    return call('search', site, keyword, page)['rooms']


def search_anchors(site, keyword, page=1):
    return call('searchanchors', site, keyword, page)['anchors']
