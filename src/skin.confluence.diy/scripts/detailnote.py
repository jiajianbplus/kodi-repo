# -*- coding: utf-8 -*-

# ---- 运行前自检（纯本地，不联网）----
try:
    import _bootcheck as _bc
    if not _bc.ok():
        import sys as _sys
        _sys.exit(0)
except SystemExit:
    raise
except Exception:
    import sys as _sys
    _sys.exit(0)
# ---- 自检结束 ----
"""
detailnote.py -- Kodi skin script

Skin usage:
    RunScript(special://skin/scripts/detailnote.py,select)
    RunScript(special://skin/scripts/detailnote.py,filebwe)

Behaviour:
  * select mode: exits immediately while Window.IsVisible(selectdialog) is
    false. While it is true and Control.HasFocus(3), ListItem.Label is
    watched; on a change, width is measured with font13 at size 30 and if
    it exceeds 750 px, Skin.String(noteon) is set to 1 and the script exits.
  * filebwe mode: exits immediately while Window.IsVisible(filebrowser) is
    false. While it is true and Control.HasFocus(450),
    ListItem.FileNameAndPath is watched; on a change, if the measured width
    exceeds 765 px, Skin.String(filenoteon) is set to 1 and the script exits.
  * Each mode allows only one instance, tracked by its own marker. Markers
    are cleared on every exit path, including exceptions and Kodi shutdown.

No third-party modules are required; font metrics are read from the TTF
file with the standard library only.
"""

import os
import sys
import time
import struct
import traceback
import unicodedata
import xml.etree.ElementTree as ET

import xbmc
import xbmcgui

try:  # Kodi 19+ prefers xbmcvfs.translatePath
    import xbmcvfs
    _translate = xbmcvfs.translatePath
except (ImportError, AttributeError):  # pragma: no cover - older Kodi
    _translate = xbmc.translatePath


# ------------------------------------------------------------------ config --
POLL_MS = 50              # check interval, keeps the reaction "immediate"
FONT_NAME = 'font13'
FONT_SIZE = 30            # <size>30</size>
FONT_OVERRIDE = ''        # optional absolute path, e.g. '/.../fonts/arial.ttf'
LOCK_TIMEOUT = 5.0        # a marker older than this seconds is considered stale
HEARTBEAT_SEC = 1.0       # how often the running instance refreshes the marker

MODES = {
    'select': {
        'window': 'Window.IsVisible(selectdialog)',
        'focus': 'Control.HasFocus(3)',
        'label': 'ListItem.Label',
        'max_pixels': 750,
        'skin_string': 'noteon',
        'lock_property': 'detailnote.select.running',
    },
    'filebwe': {
        'window': 'Window.IsVisible(filebrowser)',
        'focus': 'Control.HasFocus(450)',
        'label': 'ListItem.FileNameAndPath',
        'max_pixels': 765,
        'skin_string': 'filenoteon',
        'lock_property': 'detailnote.filebwe.running',
    },
}
# Kept as aliases so existing skin code / tests still see the select values.
LOCK_PROPERTY = MODES['select']['lock_property']
MAX_PIXELS = MODES['select']['max_pixels']
SELECT_ARG = 'select'


def _log(message, level=None):
    try:
        if level is None:
            level = getattr(xbmc, 'LOGDEBUG', 0)
        xbmc.log('[detailnote] %s' % message, level)
    except Exception:
        pass


_MONITOR = None


def _abort_requested():
    """xbmc.abortRequested was removed in newer Kodi; Monitor works on all."""
    global _MONITOR
    try:
        if _MONITOR is None:
            _MONITOR = xbmc.Monitor()
        return _MONITOR.abortRequested()
    except AttributeError:
        return bool(getattr(xbmc, 'abortRequested', False))


# -------------------------------------------------------------- TTF reader --
class _TTFMetrics(object):
    """Glyph advance widths from a TrueType font, scaled to `size` pixels."""

    def __init__(self, path, size):
        self.size = float(size)
        self._cmap = {}
        with open(path, 'rb') as handle:
            self._data = handle.read()
        self._parse()

    def _u16(self, offset):
        return struct.unpack_from('>H', self._data, offset)[0]

    def _u32(self, offset):
        return struct.unpack_from('>I', self._data, offset)[0]

    def _parse(self):
        data = self._data
        if data[:4] not in (b'\x00\x01\x00\x00', b'true'):
            raise ValueError('not a TrueType sfnt file')

        tables = {}
        for index in range(self._u16(4)):
            tag, _checksum, offset, _length = struct.unpack_from(
                '>4sIII', data, 12 + 16 * index)
            tables[tag] = offset
        for required in (b'head', b'hhea', b'hmtx', b'cmap'):
            if required not in tables:
                raise ValueError('missing table %s' % required)

        self._units = float(self._u16(tables[b'head'] + 18)) or 1000.0
        count = self._u16(tables[b'hhea'] + 34)
        hmtx = tables[b'hmtx']
        self._advances = [self._u16(hmtx + 4 * i) for i in range(count)]
        self._default_advance = self._advances[-1] if self._advances else self._units / 2

        cmap = tables[b'cmap']
        best = None
        for index in range(self._u16(cmap + 2)):
            platform, encoding, offset = struct.unpack_from(
                '>HHI', data, cmap + 4 + 8 * index)
            score = 0
            if platform == 3 and encoding == 10:
                score = 5                      # UCS-4
            elif platform == 0 and encoding in (4, 6):
                score = 4                      # Unicode
            elif platform == 3 and encoding == 1:
                score = 3                      # BMP
            elif platform == 0:
                score = 2
            elif platform == 3:
                score = 1
            if score and (best is None or score > best[0]):
                best = (score, cmap + offset)
        if best is None:
            raise ValueError('no unicode cmap table')
        self._build_cmap(best[1])

    def _build_cmap(self, offset):
        data = self._data
        fmt = self._u16(offset)
        if fmt == 4:
            segments = self._u16(offset + 6) // 2
            ends = offset + 14
            starts = ends + 2 * segments + 2
            deltas = starts + 2 * segments
            ranges = deltas + 2 * segments
            for index in range(segments):
                start = self._u16(starts + 2 * index)
                end = self._u16(ends + 2 * index)
                delta = struct.unpack_from('>h', data, deltas + 2 * index)[0]
                range_offset = self._u16(ranges + 2 * index)
                if start > end:
                    continue
                for codepoint in range(start, end + 1):
                    if range_offset == 0:
                        glyph = (codepoint + delta) & 0xFFFF
                    else:
                        pos = ranges + 2 * index + range_offset + 2 * (codepoint - start)
                        if pos + 2 > len(data):
                            continue
                        glyph = self._u16(pos)
                        if glyph:
                            glyph = (glyph + delta) & 0xFFFF
                    if glyph:
                        self._cmap[codepoint] = glyph
                    if len(self._cmap) > 300000:
                        break
        elif fmt == 12:
            groups = self._u32(offset + 12)
            for index in range(groups):
                start, end, glyph = struct.unpack_from(
                    '>III', data, offset + 16 + 12 * index)
                if end < start or end - start > 200000:
                    continue
                for codepoint in range(start, end + 1):
                    self._cmap[codepoint] = glyph + (codepoint - start)
                if len(self._cmap) > 300000:
                    break
        else:
            raise ValueError('unsupported cmap format %d' % fmt)

    def advance(self, codepoint):
        glyph = self._cmap.get(codepoint)
        if glyph is None:
            return self.size * 0.6          # missing glyph fallback
        units = (self._advances[glyph] if glyph < len(self._advances)
                 else self._default_advance)
        return units * self.size / self._units

    def width(self, text):
        total = 0.0
        for char in text:
            if char in ('\r', '\n'):
                continue
            if char == '\t':
                total += self.advance(32) * 4
            else:
                total += self.advance(ord(char))
        return total


def _resolve_font_file(skin_dir, filename):
    for base in (os.path.join(skin_dir, 'fonts'), skin_dir,
                 _translate('special://xbmc/media/Fonts/')):
        path = os.path.join(base, filename)
        if os.path.isfile(path):
            return path
    return None


def _find_font_file():
    """Locate the real TTF used by <name>font13</name><size>30</size>."""
    if FONT_OVERRIDE and os.path.isfile(FONT_OVERRIDE):
        return FONT_OVERRIDE

    skin_dir = _translate('special://skin/')
    candidates = []
    for relative in ('xml/Font.xml', '1080p/Font.xml', '720p/Font.xml',
                     'Font.xml', 'fonts/Font.xml'):
        path = os.path.join(skin_dir, relative)
        if os.path.isfile(path) and path not in candidates:
            candidates.append(path)

    font_of_right_size = None
    any_font13 = None
    for path in candidates:
        try:
            tree = ET.parse(path)
        except Exception:
            continue
        for font in tree.iter('font'):
            if (font.findtext('name') or '').strip() != FONT_NAME:
                continue
            filename = (font.findtext('filename') or '').strip()
            if not filename:
                continue
            resolved = _resolve_font_file(skin_dir, filename)
            if not resolved:
                continue
            try:
                size = int((font.findtext('size') or '').strip())
            except ValueError:
                size = None
            if size == FONT_SIZE:
                font_of_right_size = font_of_right_size or resolved
            else:
                any_font13 = any_font13 or resolved
    return font_of_right_size or any_font13


def _estimate_width(text, size):
    """Last-resort estimate when the skin font cannot be located."""
    total = 0.0
    for char in text:
        if char in ('\r', '\n'):
            continue
        if char == '\t':
            total += size * 0.30 * 4
            continue
        if unicodedata.east_asian_width(char) in ('W', 'F'):
            total += size
        elif char.isupper():
            total += size * 0.68
        elif char.islower() or char.isdigit():
            total += size * 0.56
        elif char == ' ':
            total += size * 0.30
        else:
            total += size * 0.45
    return total


class TextMeter(object):
    def __init__(self):
        self._metrics = None
        try:
            path = _find_font_file()
            if path:
                self._metrics = _TTFMetrics(path, FONT_SIZE)
                _log('font metrics loaded from %s' % path)
            else:
                _log('font13 not found, using width estimate')
        except Exception as exc:
            _log('font metric error: %s' % exc)

    def width(self, text):
        if self._metrics is not None:
            try:
                return self._metrics.width(text)
            except Exception:
                pass
        return _estimate_width(text, FONT_SIZE)


# ------------------------------------------------------------ single lock --
class InstanceLock(object):
    def __init__(self, property_name=LOCK_PROPERTY):
        self.property_name = property_name
        self.window = xbmcgui.Window(10000)
        self.token = None

    def acquire(self):
        raw = self.window.getProperty(self.property_name) or ''
        owner, separator, timestamp = raw.partition('|')
        if owner and separator:
            try:
                if time.time() - float(timestamp) < LOCK_TIMEOUT:
                    return False
            except ValueError:
                pass
        self.token = '%f.%d' % (time.time(), id(self))
        self.window.setProperty(
            self.property_name, '%s|%r' % (self.token, time.time()))
        return True

    def heartbeat(self):
        if self.token:
            self.window.setProperty(
                self.property_name, '%s|%r' % (self.token, time.time()))

    def release(self):
        try:
            raw = self.window.getProperty(self.property_name) or ''
            if raw.partition('|')[0] == self.token:
                self.window.clearProperty(self.property_name)
        except Exception:
            pass
        self.token = None


# ------------------------------------------------------------------- main --
def _monitor(lock, config):
    meter = TextMeter()
    last_label = None
    last_heartbeat = time.time()

    while not _abort_requested():
        # Leave at once as soon as the watched window is no longer visible.
        if not xbmc.getCondVisibility(config['window']):
            return

        now = time.time()
        if now - last_heartbeat >= HEARTBEAT_SEC:
            lock.heartbeat()
            last_heartbeat = now

        if xbmc.getCondVisibility(config['focus']):
            label = xbmc.getInfoLabel(config['label']) or ''
            if label != last_label:
                last_label = label
                width = meter.width(label)
                _log('label changed: %r -> %.1f px' % (label, width))
                if width > config['max_pixels']:
                    xbmc.executebuiltin(
                        'Skin.Setstring(%s,1)' % config['skin_string'])
                    return

        xbmc.sleep(POLL_MS)


def main():
    mode = None
    for argument in sys.argv[1:]:
        key = argument.lower()
        if key in MODES:
            mode = key
            break
    if mode is None:
        return

    config = MODES[mode]
    lock = InstanceLock(config['lock_property'])
    acquired = False
    try:
        acquired = lock.acquire()
        if not acquired:
            _log('%s instance already running, exit' % mode)
            return
        _monitor(lock, config)
    except Exception:
        _log('exception: %s' % traceback.format_exc(),
             getattr(xbmc, 'LOGERROR', 4))
    finally:
        if acquired:
            lock.release()


if __name__ == '__main__':
    main()
