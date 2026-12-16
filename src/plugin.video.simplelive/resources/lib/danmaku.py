# -*- coding: utf-8 -*-
"""Render live danmaku as ASS subtitles that Kodi's libass can display.

Why ASS
-------
Kodi exposes no API for drawing arbitrary 2D over the video plane; the only
supported overlay is the subtitle renderer, and Kodi uses real libass
(`DVDSubtitlesLibass`), so ASS override tags such as `\\move`, `\\pos` and
`\\alpha` work. Converting bullet comments to a subtitle file is therefore the
only way to show them.

The live-clock problem
----------------------
ASS events carry absolute timestamps, but a live stream has no meaningful zero:
Kodi's player clock starts at playback while the comments we receive are stamped
in wall-clock time. A static file can never line up.

The workaround is a ROLLING WINDOW. We keep the comments received in the last
[WINDOW] seconds and rewrite the subtitle file periodically, authoring every
event relative to the moment we wrote it. Kodi re-reads the file when its mtime
changes, so the effect is a continuous scroll. Comments already on screen are
re-emitted with a negative-enough start time to stay visible for their remaining
lifetime.

This is inherently approximate -- a comment can appear up to one refresh
interval late -- which is why the refresh interval is configurable and defaults
to something small (1.5 s).
"""

import os
import time

# ASS colours are &HAABBGGRR (alpha first, then BGR) -- not RGB.
WHITE = "&H00FFFFFF"
OUTLINE = "&H00000000"

# A comment stays on screen for this long (seconds).
LIFETIME = 8.0

# How many seconds of history the rolling file covers.
WINDOW = 9.0

# PlayRes must match what Kodi feeds libass or \\pos/\\move coordinates scale
# wrongly. Kodi forces PlayResX/Y to the viewport, so we author against 1920x1080
# and let libass scale; the coordinates below are chosen to stay readable.
PLAY_RES_X = 1920
PLAY_RES_Y = 1080

# Vertical lanes for scrolling comments.
LANES = 12
LANE_HEIGHT = 46
LANE_TOP = 12

# Horizontal speed of a scrolling comment, in pixels per second.
SCROLL_SPEED = 380.0


def _escape(text):
    """Make text safe for an ASS dialogue line."""
    if text is None:
        return ""
    text = str(text)
    # Braces introduce override blocks; backslash introduces tags.
    text = text.replace("\\", "\\\\").replace("{", "(").replace("}", ")")
    text = text.replace("\r", " ").replace("\n", " ")
    return text.strip()


def _ass_color(argb):
    """Convert '#rrggbb' (what the sidecar sends) to ASS &HAABBGGRR."""
    if not argb or not isinstance(argb, str) or not argb.startswith("#"):
        return WHITE
    hexpart = argb.lstrip("#")
    if len(hexpart) != 6:
        return WHITE
    try:
        r = int(hexpart[0:2], 16)
        g = int(hexpart[2:4], 16)
        b = int(hexpart[4:6], 16)
    except ValueError:
        return WHITE
    # Fully opaque, BGR order.
    return "&H00{:02X}{:02X}{:02X}".format(b, g, r)


def _timestamp(seconds):
    """ASS timestamps look like 0:00:01.23."""
    if seconds < 0:
        seconds = 0.0
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = seconds % 60
    return "{}:{:02d}:{:05.2f}".format(hours, minutes, secs)


class DanmakuTrack:
    """Collects comments and writes a rolling ASS file for Kodi to display."""

    def __init__(self, path, lanes=LANES, lifetime=LIFETIME, window=WINDOW):
        self.path = path
        self.lanes = max(1, lanes)
        self.lifetime = lifetime
        self.window = window
        # Each entry: {'t': receive_time, 'user': str, 'text': str, 'color': str}
        self._entries = []
        self._lane_cursor = 0
        self._last_write = 0.0
        self._written_any = False

    # -- collection --------------------------------------------------------

    def add(self, message):
        """Record one danmaku message from the sidecar."""
        kind = (message or {}).get("type")
        if kind not in ("chat", "superChat"):
            return False
        text = message.get("message")
        if not text:
            return False
        self._entries.append({
            "t": time.time(),
            "user": message.get("userName") or "",
            "text": text,
            "color": message.get("color") or "#ffffff",
            "super": kind == "superChat",
        })
        # Drop anything older than the window; it can no longer be on screen.
        cutoff = time.time() - self.window
        self._entries = [e for e in self._entries if e["t"] >= cutoff]
        return True

    def count(self):
        return len(self._entries)

    # -- rendering ---------------------------------------------------------

    def should_write(self, interval=1.5):
        return (time.time() - self._last_write) >= interval

    def write(self):
        """Write the rolling ASS file. Returns the number of events emitted."""
        now = time.time()
        self._last_write = now

        header = (
            "[Script Info]\n"
            "ScriptType: v4.00+\n"
            "Collisions: Normal\n"
            "PlayResX: {resx}\n"
            "PlayResY: {resy}\n"
            "WrapStyle: 2\n"
            "ScaledBorderAndShadow: yes\n"
            "\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, "
            "ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
            "Alignment, MarginL, MarginR, MarginV, Encoding\n"
            "Style: DM,Arial,40,{white},{white},{outline},&H80000000,0,0,0,0,"
            "100,100,0,0,1,2,1,7,0,0,0,1\n"
            "Style: DMSC,Arial,44,&H0000D7FF,&H0000D7FF,{outline},&H80000000,-1,"
            "0,0,0,100,100,0,0,1,2,2,7,0,0,0,1\n"
            "\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
            "Effect, Text\n"
        ).format(resx=PLAY_RES_X, resy=PLAY_RES_Y, white=WHITE, outline=OUTLINE)

        lines = []
        emitted = 0
        for entry in self._entries:
            # How long this comment has already been visible.
            age = now - entry["t"]
            if age >= self.lifetime:
                continue
            # Author the event relative to the moment we write the file: it
            # started `age` seconds ago and lives for the remainder.
            start = -age
            end = self.lifetime - age
            lane = self._lane_cursor % self.lanes
            self._lane_cursor += 1
            y = LANE_TOP + lane * LANE_HEIGHT

            text = _escape(entry["text"])
            style = "DMSC" if entry.get("super") else "DM"
            if entry.get("super"):
                # Super chats are centred and static so they stand out.
                body = "{{\\pos({}, {})}}{}".format(PLAY_RES_X // 2, y, text)
            else:
                # Scroll right-to-left across the full width.
                body = "{{\\move({}, {}, {}, {}, 0, {})}}{}".format(
                    PLAY_RES_X, y, -PLAY_RES_X, y,
                    int((PLAY_RES_X * 2) / SCROLL_SPEED * 1000),
                    text)

            lines.append("Dialogue: 0,{},{},{},,0,0,0,,{}".format(
                _timestamp(start), _timestamp(end), style, body))
            emitted += 1

        payload = header + "\n".join(lines) + "\n"

        # Write atomically: Kodi may read the file at any moment, and a
        # half-written ASS file makes it drop the whole track.
        tmp = self.path + ".tmp"
        try:
            directory = os.path.dirname(self.path)
            if directory and not os.path.isdir(directory):
                os.makedirs(directory)
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(payload)
            if os.path.exists(self.path):
                os.remove(self.path)
            os.rename(tmp, self.path)
            self._written_any = True
        except OSError:
            return 0
        return emitted

    def close(self):
        """Remove the subtitle file so Kodi stops showing stale comments."""
        for path in (self.path, self.path + ".tmp"):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
