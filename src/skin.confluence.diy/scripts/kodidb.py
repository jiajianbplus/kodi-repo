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
"""定位 Kodi 当前正在使用的数据库 (MyVideosNNN.db / TexturesNN.db)。

可在两种环境运行:
  * Kodi 内置 Python: import kodidb; kodidb.get_video_db_path()
                                     kodidb.get_texture_db_path()
  * SSH / 系统 Python: python3 kodidb.py             -> 视频库路径
                       python3 kodidb.py --texture  -> 纹理库路径
                       python3 kodidb.py --all      -> 两者

判定优先级 (不依赖硬编码版本号、文件名前缀、核心类型或 mtime):
  1. kodi.log (必要时 kodi.old.log) 中最后一条
     "Running database version <Name>NNN" —— Kodi 启动时自报, 最权威
  2. 数据库目录中数字版本号最大的 <Name>NNN.db (必须按 int 排序)
  3. 用 SQLite version 表校验 idVersion 与文件名一致, 排除残留/损坏文件
  4. 都失败时退回数字版本号最大者

兼容 Kodi 20/21/22 及各类定制核心 (LibreELEC / CoreELEC / NO / Windows)。
"""

import os
import re
import sqlite3

DB_NAME_RE = re.compile(r"^MyVideos(\d+)\.db$", re.IGNORECASE)
LOG_VER_RE = re.compile(r"Running database version\s+MyVideos(\d+)", re.IGNORECASE)
TEXTURE_DB_NAME_RE = re.compile(r"^Textures(\d+)\.db$", re.IGNORECASE)
TEXTURE_LOG_VER_RE = re.compile(r"Running database version\s+Textures(\d+)", re.IGNORECASE)


def _vfs():
    try:
        import xbmcvfs
        return xbmcvfs
    except Exception:
        return None


def _translate(vfs_path):
    """把 special:// 路径解析成本地绝对路径; 需要多轮, 因为 profile -> masterprofile。"""
    vfs = _vfs()
    if not vfs:
        return None
    p = vfs_path
    for _ in range(4):
        try:
            p = vfs.translatePath(p)
        except Exception:
            return None
        if not p:
            return None
        if not p.startswith("special://"):
            return p
    return None


def get_database_dir():
    def has_dbs(p):
        # 目录存在还不够: 有些机器上 ~/.kodi/userdata/Database 是空的残留目录,
        # 命中它会导致找不到任何 db。必须确实含 MyVideos*.db / Textures*.db。
        try:
            return any(DB_NAME_RE.match(n) or TEXTURE_DB_NAME_RE.match(n)
                       for n in _listdir(p))
        except Exception:
            return False

    vfs = _vfs()
    if vfs:
        for p in ("special://database/",
                  "special://profile/Database/",
                  "special://userdata/Database/",
                  "special://masterprofile/Database/"):
            real = _translate(p)
            if real and has_dbs(real):
                return real.rstrip("/\\")
    appdata = os.environ.get("APPDATA", "")
    candidates = ["/storage/.kodi/userdata/Database"]
    if appdata:
        candidates.append(os.path.join(appdata, "Kodi", "userdata", "Database"))
    candidates.append(os.path.expanduser("~/.kodi/userdata/Database"))
    for p in candidates:
        if p and has_dbs(p):
            return p
    return None


def get_log_dir():
    vfs = _vfs()
    if vfs:
        real = _translate("special://logpath/")
        if real and os.path.isdir(real):
            return real.rstrip("/\\")
    # Windows 版 Kodi 把 kodi.log 直接放在 %APPDATA%\Kodi 下, 不在 temp 子目录
    for p in ("/storage/.kodi/temp",
              os.path.expanduser("~/.kodi/temp"),
              os.path.join(os.environ.get("APPDATA", ""), "Kodi"),
              os.path.expanduser("~/.kodi")):
        if p and os.path.isdir(p) and (
                os.path.isfile(os.path.join(p, "kodi.log")) or
                os.path.isfile(os.path.join(p, "kodi.old.log"))):
            return p
    return None


def _listdir(path):
    vfs = _vfs()
    if vfs:
        try:
            _, files = vfs.listdir(path)
            return list(files)
        except Exception:
            pass
    try:
        return os.listdir(path)
    except Exception:
        return []


def _read_text(path):
    vfs = _vfs()
    if vfs:
        try:
            f = vfs.File(path, "r")
            data = f.read()
            f.close()
            if isinstance(data, bytes):
                return data.decode("utf-8", "ignore")
            return str(data)
        except Exception:
            pass
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", "ignore")
    except Exception:
        return ""


def _schema_version(db_path):
    """读取 db 内 version 表, 只读连接避免与 Kodi 争锁。"""
    try:
        con = sqlite3.connect("file:%s?mode=ro" % db_path, uri=True, timeout=2)
        try:
            row = con.execute("SELECT idVersion FROM version LIMIT 1").fetchone()
        finally:
            con.close()
        return int(row[0]) if row else None
    except Exception:
        return None


def _resolve_db_path(name_re, log_re, label, logger=None):
    """视频库 / 纹理库共用的定位逻辑; label 仅用于日志文案。"""
    def log(msg):
        if callable(logger):
            try:
                logger("[kodidb] " + msg)
            except Exception:
                pass

    db_dir = get_database_dir()
    if not db_dir:
        log("找不到 Kodi 数据库目录")
        return None

    candidates = {}
    for name in _listdir(db_dir):
        m = name_re.match(name)
        if m:
            candidates[int(m.group(1))] = os.path.join(db_dir, name)
    if not candidates:
        log("目录中没有 %s*.db: %s" % (label, db_dir))
        return None

    # 1) Kodi 启动日志自报的版本 —— 权威答案
    log_dir = get_log_dir()
    if log_dir:
        for fname in ("kodi.log", "kodi.old.log"):
            hits = log_re.findall(_read_text(os.path.join(log_dir, fname)))
            if not hits:
                continue
            ver = int(hits[-1])
            if ver in candidates:
                log("%s 报告 %s%d, 采用 %s" % (fname, label, ver, candidates[ver]))
                return candidates[ver]
            log("%s 报告 %s%d, 但目录中无此文件, 改用目录推断" % (fname, label, ver))
            break

    # 2) 数字版本号最大 + version 表校验
    for ver in sorted(candidates, reverse=True):
        path = candidates[ver]
        if _schema_version(path) == ver:
            log("按 schema 校验确定 %s%d: %s" % (label, ver, path))
            return path

    # 3) 兜底
    ver = max(candidates)
    log("schema 校验失败, 退回最大版本号 %s%d" % (label, ver))
    return candidates[ver]


def get_video_db_path(logger=None):
    """返回当前活动视频数据库 (MyVideosNNN.db) 的本地绝对路径, 找不到返回 None。"""
    return _resolve_db_path(DB_NAME_RE, LOG_VER_RE, "MyVideos", logger)


def get_texture_db_path(logger=None):
    """返回当前活动纹理数据库 (TexturesNN.db) 的本地绝对路径, 找不到返回 None。"""
    return _resolve_db_path(TEXTURE_DB_NAME_RE, TEXTURE_LOG_VER_RE, "Textures", logger)


if __name__ == "__main__":
    import sys
    if "--texture" in sys.argv:
        print(get_texture_db_path() or "NOT_FOUND")
    elif "--all" in sys.argv:
        print("video=" + str(get_video_db_path() or "NOT_FOUND"))
        print("texture=" + str(get_texture_db_path() or "NOT_FOUND"))
    else:
        print(get_video_db_path() or "NOT_FOUND")
