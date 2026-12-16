# SPDX-License-Identifier: GPL-2.0-only
# Copyright (C) 2016-present Team LibreELEC (https://libreelec.tv)

import os
import subprocess

import xbmc
import xbmcaddon
import xbmcvfs


def restart_if_replaced(unit, executable):
    status = subprocess.run(
        ['systemctl', 'show', '-p', 'MainPID', '--value', unit],
        capture_output=True, text=True,
    )
    pid = status.stdout.strip()
    if status.returncode or not pid.isdecimal() or pid == '0':
        return

    running = f'/proc/{pid}/exe'
    try:
        name = os.path.basename(os.readlink(running))
        if name not in ('clouddrive', 'clouddrive (deleted)') or os.path.samefile(running, executable):
            return
    except FileNotFoundError:
        return

    if subprocess.call(['systemctl', 'try-restart', unit]):
        xbmc.log(f'{unit}: could not restart the updated executable', xbmc.LOGERROR)


class Monitor(xbmc.Monitor):
    def __init__(self):
        super().__init__()
        addon = xbmcaddon.Addon()
        self.unit = addon.getAddonInfo('id') + '.service'
        path = xbmcvfs.translatePath(addon.getAddonInfo('path'))
        restart_if_replaced(self.unit, os.path.join(path, 'bin', 'clouddrive'))

    def onSettingsChanged(self):
        subprocess.call(['systemctl', 'restart', self.unit])


if __name__ == '__main__':
    Monitor().waitForAbort()
