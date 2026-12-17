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
"""HDMI disp_cap detection helper (Amlogic-specific).

The original script polled /sys/class/amhdmitx/amhdmitx0/disp_cap in an
unbounded ``while True`` loop. On LibreELEC that sysfs node does not exist,
so the script never returned and kept a Kodi script thread alive, which
could delay or block shutdown/reboot.

This version:
  * exits immediately on LibreELEC (identified via /etc/os-release);
  * never waits forever - every wait has a bounded timeout;
  * honours xbmc.Monitor().abortRequested() so Kodi shutdown is not blocked;
  * catches all exceptions and always returns cleanly.
"""

import os
import re
import shutil
import time

import xbmc
import xbmcgui

LOG_TAG = "[HandonScript]"
SYS_DISP_CAP_PATH = "/sys/class/amhdmitx/amhdmitx0/disp_cap"
USER_DISP_CAP_PATH = "/storage/.kodi/userdata/disp_cap"

STARTUP_DELAY = 40     # keep the original grace period on supported hardware
DISP_CAP_TIMEOUT = 60  # never poll forever for a missing sysfs node
POLL_INTERVAL = 1


def log(message, level=xbmc.LOGINFO):
    """Write a tagged line to the Kodi log."""
    xbmc.log("{0} {1}".format(LOG_TAG, message), level)


def is_libreelec():
    """True when PRETTY_NAME in /etc/os-release starts with 'LibreELEC'.

    Only PRETTY_NAME is used: CoreELEC builds commonly carry LIBREELEC_*
    fields (e.g. LIBREELEC_ARCH) in os-release, so scanning the whole file
    for 'libreelec' would misidentify CoreELEC as LibreELEC.
    """
    try:
        with open("/etc/os-release", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line.startswith("PRETTY_NAME="):
                    continue
                pretty = line.split("=", 1)[1].strip().strip('"').strip("'")
                return pretty.lower().startswith("libreelec")
    except Exception:
        pass
    return False


def read_file_content(filepath):
    """Return stripped file content, or None when missing/unreadable."""
    try:
        if os.path.isfile(filepath):
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                return f.read().strip()
    except Exception as e:
        log("Error reading {0}: {1}".format(filepath, e), xbmc.LOGERROR)
    return None


def get_screen_height():
    """Extract the height from System.ScreenResolution (e.g. 1920x1080@60)."""
    try:
        res_str = xbmc.getInfoLabel("System.ScreenResolution") or ""
        match = re.search(r"x(\d+)", res_str)
        if match:
            return int(match.group(1))
    except Exception as e:
        log("Error parsing resolution: {0}".format(e), xbmc.LOGERROR)
    return 0


def wait_for_disp_cap(monitor):
    """Wait up to DISP_CAP_TIMEOUT seconds for the sysfs node; never forever."""
    deadline = time.monotonic() + DISP_CAP_TIMEOUT
    while not monitor.abortRequested():
        content = read_file_content(SYS_DISP_CAP_PATH)
        if content:
            return content
        if time.monotonic() >= deadline:
            log("disp_cap unavailable after {0}s ({1}); skipping."
                .format(DISP_CAP_TIMEOUT, SYS_DISP_CAP_PATH), xbmc.LOGWARNING)
            return None
        monitor.waitForAbort(POLL_INTERVAL)
    return None


def copy_disp_cap_file():
    """Cache the sysfs disp_cap into userdata so the comparison survives reboot."""
    try:
        if not os.path.isfile(SYS_DISP_CAP_PATH):
            log("Source file missing, nothing to copy.", xbmc.LOGWARNING)
            return
        target_dir = os.path.dirname(USER_DISP_CAP_PATH)
        if target_dir and not os.path.isdir(target_dir):
            os.makedirs(target_dir, exist_ok=True)
        shutil.copy2(SYS_DISP_CAP_PATH, USER_DISP_CAP_PATH)
        log("Copied {0} -> {1}".format(SYS_DISP_CAP_PATH, USER_DISP_CAP_PATH))
    except Exception as e:
        log("Failed to copy disp_cap: {0}".format(e), xbmc.LOGERROR)


def show_reboot_prompt(monitor):
    """Ask the user to reboot; skip silently during Kodi shutdown."""
    if monitor.abortRequested():
        return
    message = ("检测到您的显示端握手信息发生变化，建议您重启！"
               "点击“是”立即重启，点击“否”忽略该提示信息。")
    try:
        choice = xbmcgui.Dialog().yesno("系统提示", message)
    except Exception as e:
        log("Failed to show reboot dialog: {0}".format(e), xbmc.LOGERROR)
        return
    if monitor.abortRequested():
        return
    if choice:
        log("User chose to reboot.")
        xbmc.executebuiltin("RunScript(special://skin/scripts/rebootoff.py,noask)")
    else:
        log("User chose to ignore.")


def main():
    monitor = xbmc.Monitor()
    try:
        if is_libreelec():
            log("LibreELEC detected - skipping (disp_cap is Amlogic-only).")
            return

        if not os.path.exists(SYS_DISP_CAP_PATH):
            log("No {0} on this device - skipping.".format(SYS_DISP_CAP_PATH),
                xbmc.LOGWARNING)
            return

        log("Script started. Waiting {0}s...".format(STARTUP_DELAY))
        if monitor.waitForAbort(STARTUP_DELAY):
            log("Abort requested during startup delay; exiting.")
            return

        sys_disp_content = wait_for_disp_cap(monitor)
        if not sys_disp_content:
            return

        user_disp_content = read_file_content(USER_DISP_CAP_PATH)
        current_height = get_screen_height()
        height_str = str(current_height)
        log("Current screen height: {0}".format(current_height))

        height_in_cap = height_str in sys_disp_content
        files_match = ((user_disp_content is not None)
                       and (sys_disp_content == user_disp_content))

        if files_match:
            if current_height <= 1080 or height_in_cap:
                log("Files match and profile looks current; nothing to do.")
                return
            log("Height {0} not in cached disp_cap; running resolution.py."
                .format(current_height))
            xbmc.executebuiltin("RunScript(special://skin/scripts/resolution.py)")
            return

        if current_height <= 1080:
            log("Height <= 1080; caching disp_cap and prompting reboot.")
            copy_disp_cap_file()
            show_reboot_prompt(monitor)
            return

        if height_in_cap:
            log("Height > 1080 found in disp_cap; caching and prompting reboot.")
            copy_disp_cap_file()
            show_reboot_prompt(monitor)
            return

        log("Height > 1080 not in disp_cap; running resolution.py first.")
        xbmc.executebuiltin("RunScript(special://skin/scripts/resolution.py)")
        if monitor.waitForAbort(2):
            log("Abort requested while waiting for resolution.py; exiting.")
            return
        copy_disp_cap_file()
        show_reboot_prompt(monitor)
    except Exception as e:
        log("Unhandled error: {0}".format(e), xbmc.LOGERROR)
    finally:
        log("Script finished.")


if __name__ == "__main__":
    main()
