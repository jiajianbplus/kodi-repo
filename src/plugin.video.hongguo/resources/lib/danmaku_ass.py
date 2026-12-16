"""Build an ASS (Advanced SubStation Alpha) file from 弹幕 (danmaku) items.

Kodi cannot float a WindowXML over the video player, so the bullet comments are
rendered as a styled ASS subtitle track overlaid via ``ListItem.setSubtitles``.
As a subtitle format ASS has no native scrolling, so each comment is animated
with the ``\\move`` override tag (right edge -> off the left edge) over its
visible window, which produces the classic flying-danmaku effect.
"""

import os
try:
    import xbmcvfs
except ImportError:  # standalone smoke test outside Kodi
    xbmcvfs = None

# 720p canvas; comments are positioned against this resolution.
PLAYRES_X = 1280
PLAYRES_Y = 720
FONTNAME = 'Noto Sans CJK SC'
FONTSIZE = 26
# Rough advance width of a CJK glyph in pixels (font size is ~square for CJK).
GLYPH_W = FONTSIZE * 0.95
# Seconds a comment takes to cross the screen when no tighter gap is available.
TRAVEL_S = 8.0
# Vertical band the comments occupy (avoid the very top control area).
TOP_MARGIN = 96
BOTTOM_MARGIN = 96
# Minimum vertical gap between two simultaneously visible rows.
ROW_GAP = FONTSIZE + 8
# Maximum simultaneous rows before we wrap and reuse the top row.
MAX_ROWS = max(1, int((PLAYRES_Y - TOP_MARGIN - BOTTOM_MARGIN) / ROW_GAP))

PRIMARY_COLOUR = '&H00FFFFFF'  # opaque white (AABBGGRR)
OUTLINE_COLOUR = '&H00000000'
SHADOW_COLOUR = '&H00000000'


def _ms_to_ass(millis):
    """Format milliseconds as ``H:MM:SS.cc`` for ASS timestamps."""
    millis = max(0, int(millis))
    cs = (millis % 1000) // 10
    total = millis // 1000
    hours, rem = divmod(total, 3600)
    minutes, seconds = divmod(rem, 60)
    return '{:d}:{:02d}:{:02d}.{:02d}'.format(hours, minutes, seconds, cs)


def _escape(text):
    """Escape ASS line-text metacharacters (\\, {, })."""
    return text.replace('\\', '\\\\').replace('{', '\\{').replace('}', '\\}')


def danmaku_to_ass(items, duration_ms):
    """Return ASS file contents for ``items`` (``{'time_ms','text'}`` list).

    ``duration_ms`` is the total episode length; comments that would run past the
    end are clamped so they still finish before the track ends.
    """
    lines = [
        '[Script Info]',
        'ScriptType: v4.00+',
        'PlayResX: {}'.format(PLAYRES_X),
        'PlayResY: {}'.format(PLAYRES_Y),
        'WrapStyle: 2',
        'ScaledBorderAndShadow: yes',
        '',
        '[V4+ Styles]',
        'Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, '
        'OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, '
        'ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, '
        'Alignment, MarginL, MarginR, MarginV, Encoding',
        'Style: Default,{},{},{},&H000000FF,{},{},0,0,0,0,100,100,0,0,1,2,0,'
        '7,20,20,0,1'.format(FONTNAME, FONTSIZE, PRIMARY_COLOUR,
                             OUTLINE_COLOUR, SHADOW_COLOUR),
        '',
        '[Events]',
        'Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, '
        'Effect, Text',
    ]

    end_total = max(duration_ms, 1000)
    row_cursor = 0
    last_time = [-1] * MAX_ROWS
    events = []
    for item in sorted(items, key=lambda row: row['time_ms']):
        start = item['time_ms']
        text = _escape(str(item.get('text') or '').strip())
        if not text:
            continue
        # Pick the next free vertical row, reusing the one freed earliest.
        row = min(range(MAX_ROWS), key=lambda r: last_time[r])
        # Top-aligned lane: the anchor is the text's top-left corner (\an7),
        # so ``y`` is the lane's top edge measured from the top of the canvas.
        y = TOP_MARGIN + row * ROW_GAP
        last_time[row] = start
        est_width = max(int(GLYPH_W * len(text)), 40)
        x_start = float(PLAYRES_X)
        x_end = float(-est_width)
        # Visible window: until the next comment in the same row, capped.
        gap = next((other['time_ms'] - start
                    for other in items
                    if other['time_ms'] > start), 0)
        visible = max(2000, min(int(gap) if gap else TRAVEL_S * 1000,
                                TRAVEL_S * 1000))
        end = start + visible
        if end > end_total:
            end = end_total
        start_ass = _ms_to_ass(start)
        end_ass = _ms_to_ass(end)
        # \an7 = top-left anchor; \move scrolls the comment right -> left
        # across the top lane band, appearing at its time_ms (timeline-synced).
        override = r'\an7\move({:.0f},{:.0f},{:.0f},{:.0f})'.format(
            x_start, y, x_end, y)
        events.append('Dialogue: 0,{},{},Default,,0,0,0,,{}\\{}'.format(
            start_ass, end_ass, override, text))
    lines.extend(events)
    return '\n'.join(lines) + '\n'


def write_danmaku_ass(items, duration_ms, filename='hongguo_danmaku.ass'):
    """Write the ASS track to ``special://temp`` and return the path."""
    path = 'special://temp/{}'.format(filename)
    content = danmaku_to_ass(items, duration_ms)
    try:
        file_handle = xbmcvfs.File(path, 'w')
        try:
            file_handle.write(content.encode('utf-8'))
        finally:
            file_handle.close()
    except Exception:
        # Fall back to a plain temp path if the VFS helper is unavailable.
        plain = os.path.join(xbmcvfs.translatePath('special://temp'), filename)
        with open(plain, 'wb') as handle:
            handle.write(content.encode('utf-8'))
        return plain
    return path
