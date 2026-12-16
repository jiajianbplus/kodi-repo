# SPDX-License-Identifier: GPL-3.0-only
"""Process memory measurement and reclamation for the long-lived service.

Why this exists
---------------
The playback service is a single Python process that stays alive for the whole
Kodi session.  Watching episode after episode allocates and frees megabytes of
video data, playlists and index tables over and over.  CPython returns most of
that to its own allocator, but glibc's allocator (CoreELEC, Android, Linux)
keeps the freed arena in the process instead of handing it back to the kernel,
so the resident set size (RSS) only ever climbs.  On a 1-2 GB TV box that shows
up exactly as the reported symptom: a dozen episodes in, the box runs out of
memory and Kodi (or the whole box) dies.

Three things are therefore done here, and nothing more:

1. ``rss_bytes()``       - cheap resident-set reading, no extra dependency.
2. ``trim()``            - ``gc.collect()`` plus ``malloc_trim(0)`` so freed
                           arenas actually go back to the OS.
3. ``MemoryGovernor``    - watches RSS between episodes and sheds caches (and
                           finally whole sessions) when it crosses a threshold.

Every reading is best effort: an unreadable /proc or a missing libc simply
means "unknown", and the governor then falls back to time/count based shedding
instead of staying silent.
"""
import contextlib
import gc
import os
import time

# glibc's malloc_trim(0) releases free heap memory back to the system.  It is
# the only practical way to make RSS go down again on Linux based Kodi builds.
_trim = None
try:  # pragma: no cover - platform dependent
    import ctypes

    _libc = ctypes.CDLL('libc.so.6', use_errno=True)
    _libc.malloc_trim.argtypes = [ctypes.c_size_t]
    _libc.malloc_trim.restype = ctypes.c_int
    _trim = _libc.malloc_trim
except Exception:  # pragma: no cover - Windows, macOS, musl, no ctypes
    _trim = None

_PAGE_SIZE = os.sysconf('SC_PAGE_SIZE') if hasattr(os, 'sysconf') else 4096


class _ProcessMemory(object):
    """Best-effort resident-set reader, resolved once per process.

    Kodi runs this add-on on Linux (CoreELEC, Android, LibreELEC), where
    ``/proc/self/statm`` is authoritative.  The Windows path exists only so the
    offline test suite can measure the same behaviour on a developer machine;
    it is never used on a real Kodi box.
    """

    def __init__(self):
        self._kind = None
        self._call = None
        self._handle = None
        if os.path.exists('/proc/self/statm'):
            self._kind = 'proc'
            return
        try:  # pragma: no cover - Windows only
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD),
                            ('PeakWorkingSetSize', ctypes.c_size_t),
                            ('WorkingSetSize', ctypes.c_size_t),
                            ('QuotaPeakPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaPeakNonPagedPoolUsage', ctypes.c_size_t),
                            ('QuotaNonPagedPoolUsage', ctypes.c_size_t),
                            ('PagefileUsage', ctypes.c_size_t),
                            ('PeakPagefileUsage', ctypes.c_size_t)]

            kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
            psapi = ctypes.WinDLL('psapi', use_last_error=True)
            # A handle is pointer sized; without this ctypes truncates it to a
            # 32-bit int and the call silently fails on 64-bit Python.
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            handle = kernel32.GetCurrentProcess()
            psapi.GetProcessMemoryInfo.restype = wintypes.BOOL
            psapi.GetProcessMemoryInfo.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
            counters = Counters()
            counters.cb = ctypes.sizeof(Counters)
            self._handle = handle
            self._kind = 'win'
            self._call = (psapi.GetProcessMemoryInfo, counters)
        except Exception:  # pragma: no cover - unknown platform
            self._kind = None

    def read(self):
        if self._kind == 'proc':
            try:
                with open('/proc/self/statm', 'rb') as handle:
                    fields = handle.read(256).split()
                if len(fields) >= 2:
                    return int(fields[1]) * _PAGE_SIZE
            except (OSError, ValueError, IndexError):
                return 0
            return 0
        if self._kind == 'win':  # pragma: no cover - Windows only
            try:
                import ctypes

                function, counters = self._call
                if not function(self._handle, ctypes.byref(counters), counters.cb):
                    return 0
                return int(counters.WorkingSetSize)
            except Exception:
                return 0
        return 0


_MEMORY = _ProcessMemory()


def rss_bytes():
    """Resident set size in bytes, or 0 when the platform does not expose it."""
    value = _MEMORY.read()
    if value:
        return value
    try:  # pragma: no cover - last resort on Unix without /proc
        import resource

        usage = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return int(usage) * 1024 if usage else 0
    except Exception:
        return 0


def trim():
    """Collect garbage and hand free heap back to the OS. Always safe."""
    with contextlib.suppress(Exception):
        gc.collect()
    if _trim is not None:
        with contextlib.suppress(Exception):
            _trim(0)


class MemoryGovernor(object):
    """Shed caches before the box runs out of memory.

    The governor is deliberately conservative: it never touches a session that
    is being read, and it only escalates one step at a time.  ``registry`` is
    expected to expose ``busy()``, ``expire()`` and ``drop_caches()``; any of
    them missing simply skips that step.
    """

    # RSS thresholds.  A TV box with 1 GB of RAM runs Kodi plus this service in
    # roughly 300-450 MB, so shedding starts well before anything is at risk and
    # the hard level is still far below a realistic OOM.
    SOFT_BYTES = 220 * 1024 * 1024
    HARD_BYTES = 320 * 1024 * 1024
    # How often RSS is looked at.  Reading /proc is cheap but pointless to do
    # on every service tick.
    INTERVAL = 15.0
    # Without a usable RSS reading, shed caches on a plain schedule instead.
    FALLBACK_INTERVAL = 900.0

    def __init__(self, registry=None, logger=None, soft=None, hard=None):
        self.registry = registry
        self.logger = logger or (lambda message: None)
        self.soft = int(soft or self.SOFT_BYTES)
        self.hard = int(hard or self.HARD_BYTES)
        self._last = 0.0
        self._last_shed = 0.0
        self._peak = 0

    def _log(self, message):
        try:
            self.logger(message)
        except Exception:
            pass

    # -- actions ---------------------------------------------------------
    def _soft(self, rss):
        """Free every cache that is not needed to keep playing."""
        registry = self.registry
        for name in ('drop_caches',):
            action = getattr(registry, name, None)
            if callable(action):
                with contextlib.suppress(Exception):
                    action()
        trim()
        self._log('memory: soft limit {} MB, caches dropped'.format(rss >> 20))

    def _hard(self, rss):
        """As above, plus every session that is not currently playing."""
        registry = self.registry
        for name in ('drop_caches', 'expire_all'):
            action = getattr(registry, name, None)
            if callable(action):
                with contextlib.suppress(Exception):
                    action()
        trim()
        self._log('memory: hard limit {} MB, all idle sessions dropped'.format(rss >> 20))

    def check(self, force=False):
        """Measure and react. Returns the current RSS in bytes (0 if unknown)."""
        now = time.monotonic()
        if not force and now - self._last < self.INTERVAL:
            return self._peak
        self._last = now
        rss = rss_bytes()
        if rss > self._peak:
            self._peak = rss
        if not rss:
            # Unknown: fall back to shedding on a timer so a box without a
            # readable RSS still gets periodic cleanup.  ``_last_shed`` is a
            # monotonic timestamp, not the uptime -- comparing FALLBACK_INTERVAL
            # against the raw clock would shed every single tick instead of
            # every FALLBACK_INTERVAL seconds.
            if self._last_shed and now - self._last_shed >= self.FALLBACK_INTERVAL:
                self._last_shed = now
                if self.registry is not None:
                    busy = getattr(self.registry, 'busy', None)
                    if not (callable(busy) and busy()):
                        self._soft(0)
            elif not self._last_shed:
                self._last_shed = now
            return 0
        registry = self.registry
        busy = getattr(registry, 'busy', None)
        if callable(busy) and busy():
            # Never disturb an episode that is actually being read.
            return rss
        if rss >= self.hard:
            self._hard(rss)
        elif rss >= self.soft:
            self._soft(rss)
        return rss

    def stats(self):
        rss = rss_bytes()
        if rss > self._peak:
            self._peak = rss
        return {'rss': rss, 'peak_rss': self._peak,
                'soft': self.soft, 'hard': self.hard,
                'trim': _trim is not None}
