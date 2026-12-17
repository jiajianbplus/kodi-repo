#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
本机媒体库 / 播放记录 备份与恢复
================================================================
备份：
  - 媒体库备份：Database/<video_db> + Database/<texture_db> + Thumbnails/ 整目录，
    打包为 <目录>/媒体库备份-YYYYMMDDHHMM.tar
  - 播放记录备份：addon_data/skin.confluence.diy/lastPlayed.json，
    打包为 <目录>/播放记录备份-YYYYMMDDHHMM.tar

恢复：
  - 媒体库恢复：校验 tar 内 MyVideos*.db / Textures*.db，
    与本机版本相同直接覆盖，不同则跨版本转换后覆盖；
    Thumbnails 先清空再解包还原。
  - 播放记录恢复：校验 tar 内 lastPlayed.json，覆盖本机。

tar 包内部条目使用相对 userdata 的路径前缀：
  Database/MyVideosNNN.db
  Database/TexturesNN.db
  Thumbnails/...（保持原目录结构）
  lastPlayed.json
版本探测来自 kodi.log 的 “Running database version MyVideosNNN / TexturesNN”，
并可与 Database 目录实际文件名互相校验。
所有耗时步骤通过 progress(pct, message) 回调上报进度（返回 False 表示取消）。
"""
import os
import re
import shutil
import tarfile
import tempfile
import time

from . import dbconvert as C
from . import transport as T
from .kodi_compat import log, translate_path, abort_requested

DEFAULT_BACKUP_DIR = "/storage/backup/"
USERDATA = "special://userdata"
DB_DIR = "Database"
THUMB_DIR = "Thumbnails"
LASTPLAYED_REL = "addon_data/skin.confluence.diy/lastPlayed.json"

MEDIA_PREFIX = "媒体库备份-"
PLAYED_PREFIX = "播放记录备份-"


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def human_size(nbytes):
    if nbytes is None:
        nbytes = 0
    mb = float(nbytes) / (1024.0 * 1024.0)
    if mb >= 1024:
        return "%.2f GB" % (mb / 1024.0)
    return "%.2f MB" % mb


def time_stamp():
    """返回 YYYYMMDDHHMM 形式的时间戳（用 time.localtime 规避 Kodi 内 strptime 缺失）"""
    t = time.localtime()
    return "%04d%02d%02d%02d%02d" % (
        t.tm_year, t.tm_mon, t.tm_mday, t.tm_hour, t.tm_min)


def userdata_root():
    return translate_path(USERDATA)


def _abs(rel):
    return os.path.join(userdata_root(), rel)


def _scan_tree(root):
    """返回 [(绝对路径, 相对 root 的/分隔路径, 字节数)]，按路径排序，稳定输出。"""
    out = []
    if not os.path.isdir(root):
        return out
    for dp, dirs, files in os.walk(root):
        dirs.sort()
        for f in sorted(files):
            fp = os.path.join(dp, f)
            try:
                sz = os.path.getsize(fp)
            except Exception:
                sz = 0
            rel = os.path.relpath(fp, root).replace(os.sep, "/")
            out.append((fp, rel, sz))
    return out


def _emit(progress, pct, msg):
    if not progress:
        return True
    try:
        return progress(pct, msg) is not False
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 本机数据库版本 / 文件名探测
# ---------------------------------------------------------------------------
def detect_local_databases():
    """
    探测本机当前使用的视频库/纹理库文件名与版本。
    优先读 kodi.log 的 'Running database version MyVideosNNN / TexturesNN'，
    并与 Database 目录中实际存在的文件交叉校验；日志缺失时回退到文件名推断。
    返回 dict: {video_db, texture_db, video_ver, texture_ver, source}
    """
    db_dir = _abs(DB_DIR)
    v_ver = t_ver = None
    source = "name"

    # 1) 从 kodi.log 读取
    try:
        log_path = translate_path("special://logpath/kodi.log")
        with open(log_path, "r", encoding="utf-8", errors="ignore") as f:
            text = f.read()
        v_ver, t_ver = T.parse_running_db_versions(text)
        if v_ver or t_ver:
            source = "kodi.log"
    except Exception as e:
        log("读取 kodi.log 探测版本失败: %s" % e, "error")

    # 2) 列出 Database 目录实际文件
    files = []
    try:
        files = os.listdir(db_dir)
    except Exception as e:
        log("列出 Database 目录失败: %s" % e, "error")

    def newest(prefix):
        cand = [f for f in files
                if f.lower().startswith(prefix.lower()) and f.lower().endswith(".db")]
        if not cand:
            return None
        def ver(name):
            m = re.search(r"(\d+)", name)
            return int(m.group(1)) if m else 0
        return sorted(cand, key=ver)[-1]

    def ver_from_name(name):
        if not name:
            return None
        m = re.search(r"(MyVideos|Textures)(\d+)\.db", name, re.I)
        return int(m.group(2)) if m else None

    video_db = newest("MyVideos")
    texture_db = newest("Textures")

    # 用日志版本校正文件名（若对应文件确实存在）
    if v_ver:
        want = "MyVideos%d.db" % v_ver
        if any(f.lower() == want.lower() for f in files):
            video_db = want
    if t_ver:
        want = "Textures%d.db" % t_ver
        if any(f.lower() == want.lower() for f in files):
            texture_db = want

    if not v_ver:
        v_ver = ver_from_name(video_db)
    if not t_ver:
        t_ver = ver_from_name(texture_db)

    result = {
        "video_db": video_db, "texture_db": texture_db,
        "video_ver": v_ver, "texture_ver": t_ver, "source": source,
    }
    log("本机数据库探测(%s): 视频=%s(v%s) 纹理=%s(v%s)" % (
        source, video_db, v_ver, texture_db, t_ver))
    return result


# ---------------------------------------------------------------------------
# 备份
# ---------------------------------------------------------------------------
def backup_media(dest_dir, progress=None):
    """备份本机媒体库到 dest_dir/媒体库备份-YYYYMMDDHHMM.tar。
    返回 dict: {path, name, files, bytes(打包后tar大小), raw_bytes, canceled}
    """
    if not os.path.isdir(dest_dir):
        os.makedirs(dest_dir)

    dbs = detect_local_databases()
    entries = []  # (绝对路径, tar内名称, 显示名)
    for key in ("video_db", "texture_db"):
        name = dbs.get(key)
        if name:
            fp = os.path.join(_abs(DB_DIR), name)
            if os.path.isfile(fp):
                entries.append((fp, DB_DIR + "/" + name, name))
    thumb_root = _abs(THUMB_DIR)
    for fp, rel, sz in _scan_tree(thumb_root):
        entries.append((fp, THUMB_DIR + "/" + rel, THUMB_DIR + "/" + rel))

    if not entries:
        raise RuntimeError("未找到可备份的媒体库文件（数据库/Thumbnails 均为空）")

    total_bytes = sum(os.path.getsize(fp) for fp, _, _ in entries
                      if os.path.exists(fp))
    tar_name = "%s%s.tar" % (MEDIA_PREFIX, time_stamp())
    tar_path = os.path.join(dest_dir, tar_name)
    log("媒体库备份开始: %d 个文件, 原始 %s -> %s" % (
        len(entries), human_size(total_bytes), tar_path))

    done = 0
    count = 0
    with tarfile.open(tar_path, "w") as tf:
        for fp, arcname, disp in entries:
            if abort_requested():
                tf.close()
                _safe_remove(tar_path)
                return {"path": None, "name": tar_name, "files": count,
                        "bytes": 0, "raw_bytes": total_bytes, "canceled": True}
            tf.add(fp, arcname=arcname, recursive=False)
            try:
                done += os.path.getsize(fp)
            except Exception:
                pass
            count += 1
            pct = 100.0 * done / max(total_bytes, 1)
            if not _emit(progress, pct, "正在打包: %s\n累计 %s" %
                         (disp, human_size(done))):
                tf.close()
                _safe_remove(tar_path)
                return {"path": None, "name": tar_name, "files": count,
                        "bytes": 0, "raw_bytes": total_bytes, "canceled": True}

    tar_size = os.path.getsize(tar_path)
    log("媒体库备份完成: %s (%d 文件, %s)" % (tar_name, count, human_size(tar_size)))
    return {"path": tar_path, "name": tar_name, "files": count,
            "bytes": tar_size, "raw_bytes": total_bytes, "canceled": False}


def backup_lastplayed(dest_dir, progress=None):
    """备份 lastPlayed.json 到 dest_dir/播放记录备份-YYYYMMDDHHMM.tar。"""
    if not os.path.isdir(dest_dir):
        os.makedirs(dest_dir)
    src = _abs(LASTPLAYED_REL)
    if not os.path.isfile(src):
        raise RuntimeError("未找到播放记录文件: %s" % src)
    tar_name = "%s%s.tar" % (PLAYED_PREFIX, time_stamp())
    tar_path = os.path.join(dest_dir, tar_name)
    _emit(progress, 40, "正在打包: lastPlayed.json")
    with tarfile.open(tar_path, "w") as tf:
        tf.add(src, arcname="lastPlayed.json", recursive=False)
    _emit(progress, 100, "打包完成: %s" % tar_name)
    tar_size = os.path.getsize(tar_path)
    log("播放记录备份完成: %s (%s)" % (tar_name, human_size(tar_size)))
    return {"path": tar_path, "name": tar_name, "bytes": tar_size,
            "canceled": False}


# ---------------------------------------------------------------------------
# tar 检查（恢复前校验）
# ---------------------------------------------------------------------------
def inspect_media_tar(tar_path):
    """解析媒体库备份 tar。
    返回 dict: {video_name, texture_name, video_ver, texture_ver,
                video_member, texture_member, thumb_members, members}
    缺少 MyVideos*.db 或 Textures*.db 时 video_name/texture_name 为 None。
    """
    with tarfile.open(tar_path, "r") as tf:
        members = tf.getmembers()

    def find_db(prefix):
        for m in members:
            base = os.path.basename(m.name)
            if m.isfile() and re.match(r"^%s\d+\.db$" % prefix, base, re.I):
                return m
        return None

    def ver_of(name):
        m = re.search(r"(MyVideos|Textures)(\d+)\.db", name or "", re.I)
        return int(m.group(2)) if m else None

    vm = find_db("MyVideos")
    tm = find_db("Textures")
    thumbs = [m for m in members if m.isfile() and
              (m.name == THUMB_DIR or m.name.startswith(THUMB_DIR + "/"))]
    vname = os.path.basename(vm.name) if vm else None
    tname = os.path.basename(tm.name) if tm else None
    return {
        "video_name": vname, "texture_name": tname,
        "video_ver": ver_of(vname), "texture_ver": ver_of(tname),
        "video_member": vm, "texture_member": tm,
        "thumb_members": thumbs, "members": members,
    }


def inspect_played_tar(tar_path):
    """返回 tar 中的 lastPlayed.json member；不存在返回 None。"""
    with tarfile.open(tar_path, "r") as tf:
        for m in tf.getmembers():
            if m.isfile() and os.path.basename(m.name) == "lastPlayed.json":
                return m
    return None


# ---------------------------------------------------------------------------
# 恢复
# ---------------------------------------------------------------------------
def _extract_member(tf, member, dst_path):
    """把 tar 成员解包到指定路径。"""
    src = tf.extractfile(member)
    if src is None:
        raise RuntimeError("无法读取 tar 成员: %s" % member.name)
    parent = os.path.dirname(dst_path)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent)
    with open(dst_path, "wb") as out:
        shutil.copyfileobj(src, out)
    return os.path.getsize(dst_path)


def _restore_database(tf, member, local_db_name, local_ver, kind, progress,
                      base_pct, span):
    """恢复单个数据库：版本/文件名相同则直接覆盖，否则转换后覆盖。
    kind: 'video' 或 'texture'。返回 (最终写入字节数, 描述)。"""
    src_name = os.path.basename(member.name)
    tmpdir = tempfile.mkdtemp(prefix="ls_restore_db_")
    try:
        tmp_src = os.path.join(tmpdir, src_name)
        _extract_member(tf, member, tmp_src)
        src_ver = (C.detect_video_version(tmp_src) if kind == "video"
                   else C.detect_texture_version(tmp_src))
        final = tmp_src
        note = "直接覆盖"
        if local_ver and src_ver != local_ver:
            # 版本不同 -> 转换
            target_name = local_db_name or src_name
            out_name = target_name if kind == "video" else target_name
            final = os.path.join(tmpdir, "converted_" + out_name)
            def cb(p, m):
                _emit(progress, base_pct + span * 0.5 * p / 100.0,
                      "转换%s %s→%s: %s" % (kind, src_ver, local_ver, m))
            if kind == "video":
                C.convert_video(tmp_src, final, local_ver, cb)
            else:
                C.convert_texture(tmp_src, final, local_ver, cb)
            note = "转换 %s→%s" % (src_ver, local_ver)
        elif local_db_name and src_name.lower() != local_db_name.lower():
            # 版本相同但文件名不同（例如日志与文件名不一致）：按本机文件名落盘
            final = os.path.join(tmpdir, local_db_name)
            shutil.copyfile(tmp_src, final)
            note = "按本机文件名落盘"

        dst_name = local_db_name or src_name
        dst = os.path.join(_abs(DB_DIR), dst_name)
        if not os.path.isdir(os.path.dirname(dst)):
            os.makedirs(os.path.dirname(dst))
        _emit(progress, base_pct + span * 0.6, "写入 %s（%s）" % (dst_name, note))
        shutil.copyfile(final, dst)
        written = os.path.getsize(dst)
        _emit(progress, base_pct + span, "%s 完成: %s" % (kind, dst_name))
        log("恢复%s: %s -> %s (%s)" % (kind, src_name, dst_name, note))
        return written, note
    finally:
        try:
            shutil.rmtree(tmpdir)
        except Exception:
            pass


def restore_media(tar_path, progress=None):
    """恢复媒体库备份。返回 dict: {name, files, bytes}。
    版本不同自动转换；Thumbnails 先清空再解包。
    """
    info = inspect_media_tar(tar_path)
    if not info["video_name"] or not info["texture_name"]:
        raise RuntimeError("所选文件不是有效的媒体库备份："
                           "必须同时包含 MyVideos*.db 和 Textures*.db 文件。")

    local = detect_local_databases()
    log("媒体库恢复: tar=%s(v%s)/%s(v%s), 本机=%s(v%s)/%s(v%s)" % (
        info["video_name"], info["video_ver"], info["texture_name"],
        info["texture_ver"], local["video_db"], local["video_ver"],
        local["texture_db"], local["texture_ver"]))

    processed = 0
    total_bytes = 0
    with tarfile.open(tar_path, "r") as tf:
        # 1) 视频库
        n, _ = _restore_database(tf, info["video_member"], local["video_db"],
                                 local["video_ver"], "video", progress, 5, 15)
        total_bytes += n
        processed += 1
        # 2) 纹理库
        n, _ = _restore_database(tf, info["texture_member"], local["texture_db"],
                                 local["texture_ver"], "texture", progress, 20, 15)
        total_bytes += n
        processed += 1

        # 3) 清空本机 Thumbnails（保留根目录本身）
        thumb_root = _abs(THUMB_DIR)
        _emit(progress, 35, "正在清理本机 Thumbnails …")
        if os.path.isdir(thumb_root):
            for entry in os.listdir(thumb_root):
                p = os.path.join(thumb_root, entry)
                try:
                    if os.path.isdir(p) and not os.path.islink(p):
                        shutil.rmtree(p)
                    else:
                        os.remove(p)
                except Exception as e:
                    log("清理 %s 失败: %s" % (p, e), "error")
                processed += 1
                if abort_requested():
                    raise RuntimeError("用户中止了恢复")
        else:
            os.makedirs(thumb_root)

        # 4) 解包 tar 中的 Thumbnails
        thumbs = info["thumb_members"]
        log("开始解包 %d 个 Thumbnails 文件" % len(thumbs))
        for i, m in enumerate(thumbs):
            if abort_requested():
                raise RuntimeError("用户中止了恢复")
            rel = m.name
            if rel.startswith(THUMB_DIR + "/"):
                rel = rel[len(THUMB_DIR) + 1:]
            elif rel == THUMB_DIR:
                continue
            # 安全：禁止路径穿越
            if not rel or rel.startswith("/") or ".." in rel.replace("\\", "/").split("/"):
                log("跳过非法 tar 路径: %s" % m.name, "error")
                continue
            out_path = os.path.join(thumb_root, rel.replace("/", os.sep))
            try:
                total_bytes += _extract_member(tf, m, out_path)
                processed += 1
            except Exception as e:
                log("解包 %s 失败: %s" % (m.name, e), "error")
            pct = 50 + 50.0 * (i + 1) / max(len(thumbs), 1)
            if not _emit(progress, pct, "正在还原: %s\n累计 %s" %
                         (rel, human_size(total_bytes))):
                raise RuntimeError("用户取消了恢复")

    name = os.path.basename(tar_path)
    log("媒体库恢复完成: %s (%d 文件, %s)" % (name, processed, human_size(total_bytes)))
    return {"name": name, "files": processed, "bytes": total_bytes,
            "bytes_human": human_size(total_bytes)}


def restore_lastplayed(tar_path, progress=None):
    """恢复播放记录。返回 dict: {name, bytes}。"""
    member = inspect_played_tar(tar_path)
    if member is None:
        raise RuntimeError("所选文件不是有效的播放记录备份：必须包含 lastPlayed.json 文件。")
    _emit(progress, 40, "正在解包: lastPlayed.json")
    with tarfile.open(tar_path, "r") as tf:
        # 先解到临时文件再原子覆盖，避免解包失败破坏原文件
        tmp = tempfile.mktemp(suffix="_lastPlayed.json")
        try:
            _extract_member(tf, member, tmp)
            dst = _abs(LASTPLAYED_REL)
            if not os.path.isdir(os.path.dirname(dst)):
                os.makedirs(os.path.dirname(dst))
            shutil.copyfile(tmp, dst)
            size = os.path.getsize(dst)
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass
    _emit(progress, 100, "恢复完成: lastPlayed.json")
    name = os.path.basename(tar_path)
    log("播放记录恢复完成: %s (%s)" % (name, human_size(size)))
    return {"name": name, "bytes": size}


def _safe_remove(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except Exception:
        pass
