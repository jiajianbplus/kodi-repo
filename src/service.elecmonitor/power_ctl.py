# -*- coding: utf-8 -*-
"""电源控制：x86 LibreELEC（x86 盒子）休眠 / 关机，ARM CoreELEC（ARM 盒子）关机 / 重启。

为什么单独成文、不塞进 collector.py：
  · `systemctl suspend / poweroff / reboot` 是 Linux 家族的路径；Windows Kodi 不走
    这条，按项目约定平台相关实现各自成文、互不共用；
  · 这里全是纯函数 + 一个延迟执行器，`_t_power.py` 能离线测，不必启动采集进程。

**3.16 起 ARM 也接进来了，但动作集不同**（2026-12-06 在 CoreELEC 盒子 上实测过：

    `systemctl poweroff` 10 秒后真断电，之后网卡不响应 ARP、8099 拒绝连接，
    魔术包叫不醒 —— 关机后只能走到机器前按机身电源键。

  所以 ARM 只给「关机 + 重启」，**不给休眠**：
  ARM 盒子的 /sys/power 里没有 mem_sleep，Amlogic 的 s2idle 唤醒链路也没配，
  休眠后大概率黑屏醒不来，比关机更糟。前端的关机确认卡必须写清「无法远程唤醒」。

安全边界（都不做）：不发魔术包（唤醒是另一件事）、不读不写 BIOS、
不碰 Kodi。动作必须在平台动作集内，且要求请求里 confirm 与 action
一致 —— 防止浏览器预取、随手 curl 把正在放映的机器关掉。

「首次关机提示」（仅 x86）只提示一次，记在运行时数据目录 power_notice.json
（4.8 起在 Kodi 的 userdata/addon_data/service.elecmonitor/，zip 升级不再丢；
不进安装包，`_pack.py` 的 DENY_NAMES 已收录）。ARM 没有 BIOS 可提，
它的「无法唤醒」警告由前端每次关机都显示，不落盘、不记忆。
"""
import json
import os
import shutil
import subprocess
import sys
import threading

import data_dir

# 动作表按平台分开（3.16）：
#   x86 LibreELEC（x86 盒子）：休眠 / 重启 / 关机 —— s2idle 能被魔术包叫醒，
#   BIOS 开了 WoL 也能从 S5 起，三个动作都说得通；
#   ARM CoreELEC（ARM 盒子）：关机 + 重启 —— 这两台的网卡断电后不响应魔术包，
#   休眠更糟（没有 mem_sleep，s2idle 醒不来），所以只给能确定的两件事。
# 三处顺序就是菜单顺序：温和的在上、危险的「关机」永远在最后。
ACTIONS = ("sleep", "reboot", "shutdown")
ACTIONS_ARM = ("shutdown", "reboot")
CMD = {"sleep": ("systemctl", "suspend"),
       "shutdown": ("systemctl", "poweroff"),
       "reboot": ("systemctl", "reboot")}
LABEL = {"sleep": "休眠", "shutdown": "关机", "reboot": "重启"}
STATE_PATH = "/sys/power/state"
NOTICE_NAME = "power_notice.json"


def actions_for(is_arm=False):
    """这台机器能做的电源动作。前端按它渲染菜单，服务端按它校验请求。"""
    return ACTIONS_ARM if is_arm else ACTIONS


def notice_path():
    """提示状态文件落在运行时数据目录（可用 ELEC_POWER_NOTICE 覆盖，测试用）。"""
    override = os.environ.get("ELEC_POWER_NOTICE")
    if override:
        return override
    return data_dir.get(NOTICE_NAME)


def notice_done(path=None):
    """BIOS 提示是否已经给用户看过（True = 已看过，以后不再弹）。"""
    try:
        with open(path or notice_path(), "r", encoding="utf-8") as fh:
            obj = json.load(fh)
    except (OSError, ValueError):
        return False
    return bool(obj.get("bios_hint"))


def mark_notice(path=None):
    """把「已提示」写盘；写不进去也不影响关机本身，只是下次会再提醒一次。"""
    target = path or notice_path()
    try:
        data_dir.ensure()
        tmp = target + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"bios_hint": True}, fh)
        os.replace(tmp, target)
        return True
    except OSError as exc:                       # noqa: BLE001
        print("[warn] 电源提示状态写盘失败: %r" % (exc,), file=sys.stderr)
        return False


def supported(plat, is_win=False, is_arm=False, state_path=None, has_cmd=None):
    """这台机器能不能显示电源键。

    x86（x86 盒子）：三个条件同时满足才算 ——

      1. 不是 Windows；
      2. 平台是 LibreELEC（小主机 那一套 systemd 才有 suspend/poweroff）；
      3. /sys/power/state 里确实有 mem —— 只有 freeze 的机器谈不上「休眠」；
      4. 系统里有 systemctl（精简系统上可能没有）。

    ARM（ARM 盒子）：只要平台是 CoreELEC 且 systemctl 在，就放开 —— 这两台上
    `poweroff / reboot` 都是 `/usr/bin/systemctl` 的软链，2026-12-06 在 CoreELEC 盒子 上
    实测 `systemctl poweroff` 十秒后真断电。**不看 /sys/power/state**：ARM 不提供
    休眠，没有 mem 也无所谓（查它只会把能关机的机器误判成不支持）。
    Windows 一律不支持。
    """
    if is_win:
        return False
    if plat not in ("libreelec", "coreelec"):
        return False
    if has_cmd is None:
        has_cmd = bool(shutil.which("systemctl"))
    if not has_cmd:
        return False
    if is_arm:
        return True
    try:
        with open(state_path or STATE_PATH, "r", encoding="utf-8") as fh:
            states = fh.read().split()
    except OSError:
        return False
    return "mem" in states


def validate(body, actions=None):
    """校验请求体，返回 (action, error)。

    actions —— 这台机器允许的动作集（默认 x86 的「休眠 + 关机」）。ARM 传
    ACTIONS_ARM，于是 sleep 会被拒 —— 那台机器的休眠是醒不来的。

    confirm 必须与 action 完全相同 —— 单靠 action 太容易被误发
    （浏览器预取、随手 curl、旧页面重放），加这一道至少是显式确认。
    """
    allowed = tuple(actions or ACTIONS)
    body = body or {}
    action = str(body.get("action") or "").strip().lower()
    if action not in allowed:
        names = " / ".join(LABEL.get(a, a) for a in allowed)
        return None, "动作只能是 " + names
    confirm = str(body.get("confirm") or "").strip().lower()
    if confirm != action:
        return None, "缺少确认标记，未执行"
    return action, None


def _default_run(cmd):
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   timeout=15, check=False)


def run(action, runner=None, delay=0.8):
    """先在 delay 秒后执行，好让 HTTP 响应先写回浏览器。

    直接同步执行 poweroff，socket 往往在响应写完之前就被切断，前端只看到
    一个失败的请求，无法区分「关机成功」与「关机失败」。
    """
    if action not in CMD:
        return False
    cmd = list(CMD[action])

    def fire():
        try:
            (runner or _default_run)(cmd)
        except Exception as exc:                 # noqa: BLE001
            print("[warn] %s 执行失败: %r" % (LABEL.get(action, action), exc),
                  file=sys.stderr)

    timer = threading.Timer(delay, fire)
    timer.daemon = True
    timer.start()
    return True
