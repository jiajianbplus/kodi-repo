# -*- coding: utf-8 -*-
"""4.8：运行时数据目录 —— Kodi 的 userdata/addon_data/service.elecmonitor/。

为什么搬：此前配置与各家登录凭证（config.json / emby.json / xiaoi.json /
pan115_session.json / peers.json / 下载过的海报……）都写在插件目录里。Kodi 用
zip 安装或升级插件时按「整目录换新」安装 —— FilesystemInstaller.InstallToFilesystem
把旧插件目录改名挪走、新目录顶上、再把旧目录递归删除，zip 里没有的文件会全部丢失
（2026-12-09 用户报告：每升一次级就要全部重新登录一遍）。
userdata/addon_data/<id>/ 是 Kodi 的插件数据标准位置：zip 安装只换插件目录、从不碰它
（只有卸载且勾选「同时删除数据」才会清）。4.8 起所有运行时数据都写到这里。

目录怎么选（_resolve）：
  1. 环境变量 ELEC_DATA_DIR —— 测试与特殊部署用，优先级最高（4.10 起转成绝对路径，
     免得 systemd / Kodi / 手工三种 cwd 解析出三个目录）；
  2. 平台的 Kodi userdata 目录（Windows 为 %APPDATA%\\Kodi\\userdata，
     LibreELEC / CoreELEC 为 /storage/.kodi/userdata，其余 Linux 为 ~/.kodi/userdata），
     且该目录必须真实存在才认 —— 宁可退回老位置也不能写错地方；
  3. 都没有 → 插件目录（老行为，主要用于离线测试 / 没有 Kodi 的机器；
     zip 升级在这些环境仍会清数据，属兜底，别当正式用法）。

迁移（migrate）：把旧版落在插件目录里的运行时数据复制到数据目录，只补缺、绝不覆盖
新文件。注意边界：zip 升级时旧插件目录本身会被整目录删掉 —— 只有「不在插件目录里」
的旧数据（比如 小主机 上 systemd 跑的 /storage/elec-monitor/ 那一份）才来得及在首启时
搬走；只有插件目录一份的机器（CoreELEC 盒子 / ARM 盒子 / Windows）升级换目录时旧数据已随旧目录被删，
搬家救不回 —— 这类机器第一次升 4.8+ 仍要重新登录一次，之后 zip 升级就不再丢了。
4.10：迁移改为「临时文件 + os.replace」原子落盘（断电不再留半截 JSON），并用
migrate.lock 串行（开机时 collector 与 Kodi 内的 plugin_entry 可能同时触发迁移），
锁超过 20 秒视为残留自动清掉；搬了多少、哪项失败会打到 stderr，不再全程静默。
"""
import os
import shutil
import sys
import time

ADDON_ID = "service.elecmonitor"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOCK_NAME = "migrate.lock"
LOCK_STALE = 20.0                    # 锁文件比这老就当残留清掉（进程被杀的那种）

# 旧版可能落在插件目录里的运行时数据（与 _pack.py 的 DENY_NAMES 对应；.tmp 一并搬，
# 4.10 起把各文件的 .tmp 都补齐了）。platform.json 其实一直写在 addon_data
# （platform_profile 用 xbmcaddon 解析），列进来只是兜底；voice_history.json 3.28 起
# 废弃、settings.json 从未启用 —— 都不列（没人读，搬了也是垃圾）。
RUNTIME_FILES = (
    "config.json", "config.json.tmp",
    "device_alias.json", "device_alias.json.tmp",
    "platform.json", "peers.json", "peers.json.tmp",
    "power_notice.json", "power_notice.json.tmp",
    "xiaoi.json", "xiaoi.json.tmp",
    "voice_last.json", "voice_last.json.tmp",
    "voice_candidates.json", "voice_candidates.json.tmp",
    "pan115_session.json", "pan115_session.json.tmp",
    "emby_home.json", "emby_home.json.tmp",
    "emby.json", "emby.json.tmp",
)
RUNTIME_DIRS = ("poster-cache",)


def _log(msg):
    """迁移动静打到 stderr（systemd → journalctl；Kodi 内 → 标准错误）。"""
    try:
        sys.stderr.write("[elec-monitor] 数据目录：%s\n" % msg)
        sys.stderr.flush()
    except Exception:                                # noqa: BLE001 —— 日志绝不炸迁移
        pass


def _profile_root():
    """Kodi 的 userdata 目录（真实路径）；不存在 / 不确定返回空串。"""
    if (os.environ.get("ELEC_DATA_DIR") or "").strip():
        return ""                                  # 环境变量已指定，无需再猜
    if os.name == "nt":
        candidates = [os.path.join(os.environ.get("APPDATA", ""), "Kodi", "userdata")]
    else:
        candidates = [
            "/storage/.kodi/userdata",             # LibreELEC / CoreELEC
            os.path.join(os.path.expanduser("~"), ".kodi", "userdata"),
        ]
    for root in candidates:
        if root and os.path.isdir(root):
            return root
    return ""


def _resolve():
    env = (os.environ.get("ELEC_DATA_DIR") or "").strip()
    if env:
        return os.path.abspath(env)
    root = _profile_root()
    if root:
        return os.path.join(root, "addon_data", ADDON_ID)
    return BASE_DIR                                # 离线 / 未知环境：老行为


DATA_DIR = _resolve()


def ensure():
    """确保数据目录存在；建不出来（只读盘等）返回 False，写入方自行兜底。"""
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        return True
    except OSError:
        return False


def get(name):
    """读数据文件用的完整路径（不建目录）。"""
    return os.path.join(DATA_DIR, name)


def data(name):
    """写数据文件用的完整路径：先确保目录存在再返回。"""
    ensure()
    return os.path.join(DATA_DIR, name)


def _copy_atomic(src, dst):
    """copy2 到临时名再 os.replace：任何时刻 dst 要么不存在要么是完整文件。"""
    tmp = "%s.mig-%d" % (dst, os.getpid())
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dst)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _acquire_lock(path):
    """O_EXCL 抢锁；残留锁（比 LOCK_STALE 老）清掉重试一次。抢到 True。"""
    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            try:
                os.write(fd, str(os.getpid()).encode("ascii"))
            finally:
                os.close(fd)
            return True
        except OSError:
            try:
                if time.time() - os.path.getmtime(path) > LOCK_STALE:
                    os.remove(path)                # 残留锁：替它清掉再抢
                    continue
            except OSError:
                pass
            return False                           # 别的进程正在搬：让给它
    return False


def migrate(base_dir=None):
    """把旧版落在插件目录里的运行时数据搬到 DATA_DIR（只补缺，绝不覆盖）。

    返回搬动的文件数。base_dir 缺省用本插件目录；DATA_DIR 与它相同（老行为兜底）
    或没有任何可搬的文件时返回 0 —— 什么都不写、连目录都不建（老注释承诺过
    「没有旧数据时是无害的空操作」）。"""
    src_base = base_dir or BASE_DIR
    try:
        if os.path.abspath(src_base) == os.path.abspath(DATA_DIR):
            return 0
    except OSError:
        return 0
    # 先点货：有没有可搬的。没有就 0（不建目录、不留锁，保持零痕迹）
    pending = []
    for name in RUNTIME_FILES:
        try:
            if os.path.isfile(os.path.join(src_base, name)) and not os.path.exists(get(name)):
                pending.append(name)
        except OSError:
            continue
    dirs = []
    for d in RUNTIME_DIRS:
        try:
            if os.path.isdir(os.path.join(src_base, d)):
                dirs.append(d)
        except OSError:
            continue
    if not pending and not dirs:
        return 0
    if not ensure() or not _acquire_lock(get(LOCK_NAME)):
        return 0
    moved = 0
    try:
        for name in pending:
            try:
                _copy_atomic(os.path.join(src_base, name), get(name))
                moved += 1
            except OSError as exc:
                _log("搬 %s 失败：%s" % (name, exc))
        for d in dirs:
            src = os.path.join(src_base, d)
            dst = get(d)
            try:
                os.makedirs(dst, exist_ok=True)
            except OSError as exc:
                _log("建 %s/ 失败：%s" % (d, exc))
                continue
            for root, _dirs, files in os.walk(src):
                rel = os.path.relpath(root, src)
                dst_root = dst if rel == "." else os.path.join(dst, rel)
                try:
                    os.makedirs(dst_root, exist_ok=True)
                except OSError:
                    continue
                for f in files:
                    s, t = os.path.join(root, f), os.path.join(dst_root, f)
                    if os.path.exists(t):
                        continue
                    try:
                        _copy_atomic(s, t)
                        moved += 1
                    except OSError as exc:
                        _log("搬 %s 失败：%s" % (os.path.relpath(s, src_base), exc))
    finally:
        try:
            os.remove(get(LOCK_NAME))
        except OSError:
            pass
    if moved:
        _log("从 %s 搬了 %d 项 → %s" % (src_base, moved, DATA_DIR))
    return moved


# 模块一被导入就搬一次：各配置在首次读取之前就位（只复制已存在的文件，
# 没有旧数据时是无害的空操作，也不会建目录）。
migrate()
