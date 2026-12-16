# SPDX-License-Identifier: GPL-3.0-only
"""Small on-disk cache for directory listings, series details and stream URLs.

Kodi kills a plug-in script that does not finish within five seconds
(``CPythonInvoker: script didn't stop in 5 seconds - let's kill it``).  Station
sources are plain web sites whose response time is outside our control, so the
only way to guarantee a responsive UI is to show cached data immediately and
refresh it in the background.

Everything here is a JSON document under the add-on profile, keyed by a hash of
a caller supplied key.  Three namespaces are used:

``home``    station category listings (page N of a category)
``detail``  a series with its episode list
``stream``  the resolved playable URL of one episode (short TTL)

The cache is deliberately tiny and self-pruning: entries older than
``MAX_AGE`` are dropped and the directory is capped at ``MAX_FILES``, so a
low-memory TV box never accumulates junk.
"""
import contextlib
import hashlib
import json
import os
import secrets
import threading
import time

MAX_AGE = 6 * 3600
MAX_FILES = 400
# Stream URLs are per-episode and can carry short lived tokens.
STREAM_MAX_AGE = 30 * 60


class ListingCache(object):
    """A namespace JSON cache with TTL reads, atomic writes and pruning."""

    def __init__(self, root, logger=None):
        self.root = root
        self.logger = logger
        self._lock = threading.Lock()
        self._pruned = False

    # -- paths ------------------------------------------------------------
    def _dir(self, kind):
        return os.path.join(self.root, kind)

    def _path(self, kind, key):
        digest = hashlib.md5(str(key).encode('utf-8')).hexdigest()
        return os.path.join(self._dir(kind), digest + '.json')

    def _log(self, message):
        if self.logger:
            try:
                self.logger(message)
            except Exception:
                pass

    # -- read / write -----------------------------------------------------
    def load(self, kind, key, ttl):
        """Return the cached payload when it is younger than ``ttl`` seconds."""
        if ttl <= 0:
            return None
        path = self._path(kind, key)
        try:
            stamp = os.path.getmtime(path)
        except OSError:
            return None
        if time.time() - stamp > ttl:
            return None
        try:
            with open(path, 'r', encoding='utf-8') as source:
                payload = json.loads(source.read())
        except (OSError, ValueError):
            return None
        if not isinstance(payload, dict) or 'value' not in payload:
            return None
        return payload['value']

    def save(self, kind, key, value):
        """Write ``value`` atomically; failures are never fatal."""
        temporary = None
        try:
            directory = self._dir(kind)
            os.makedirs(directory, exist_ok=True)
            temporary = os.path.join(directory, secrets.token_hex(6) + '.tmp')
            with open(temporary, 'w', encoding='utf-8') as output:
                json.dump({'value': value}, output, ensure_ascii=False,
                          separators=(',', ':'))
            os.replace(temporary, self._path(kind, key))
            temporary = None
        except (OSError, TypeError, ValueError) as error:
            self._log('cache write failed: ' + type(error).__name__)
        finally:
            if temporary is not None:
                with contextlib.suppress(OSError):
                    os.remove(temporary)

    # -- maintenance ------------------------------------------------------
    def prune(self, max_age=MAX_AGE, max_files=MAX_FILES):
        """Drop stale entries; runs at most once per process."""
        with self._lock:
            if self._pruned:
                return
            self._pruned = True
        try:
            entries = []
            for kind in os.listdir(self.root):
                directory = os.path.join(self.root, kind)
                if not os.path.isdir(directory):
                    continue
                for name in os.listdir(directory):
                    path = os.path.join(directory, name)
                    try:
                        stamp = os.path.getmtime(path)
                    except OSError:
                        continue
                    entries.append((stamp, path))
            now = time.time()
            for stamp, path in entries:
                if now - stamp > max_age:
                    with contextlib.suppress(OSError):
                        os.remove(path)
            if len(entries) > max_files:
                entries.sort()
                for _, path in entries[:len(entries) - max_files]:
                    with contextlib.suppress(OSError):
                        os.remove(path)
        except OSError:
            pass

    def clear(self):
        """Remove every cached entry; returns the number of files removed."""
        removed = 0
        try:
            for kind in os.listdir(self.root):
                directory = os.path.join(self.root, kind)
                if not os.path.isdir(directory):
                    continue
                for name in os.listdir(directory):
                    with contextlib.suppress(OSError):
                        os.remove(os.path.join(directory, name))
                        removed += 1
        except OSError:
            pass
        return removed
