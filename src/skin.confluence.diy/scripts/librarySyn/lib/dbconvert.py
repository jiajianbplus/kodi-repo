#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
数据库转换模块（自包含，不依赖外部模板文件）
================================================================
- 视频库: MyVideos131 <-> MyVideos149 <-> MyVideos150
- 纹理库: Textures13 <-> Textures14

schema 定义内嵌于 embedded_schemas.py，来源为三个真实版本的数据库，
因此本模块可随脚本一起部署到任意 Kodi / CoreELEC / LibreELEC 设备独立运行。
"""
import os
import re
import sqlite3
import tempfile

from .embedded_schemas import VIDEO_SCHEMAS, TEXTURE_SCHEMAS

# 版本基准信息
VIDEO_VERSIONS = {
    131: dict(it_base=0, compress=7, key="v131"),
    149: dict(it_base=1, compress=0, key="v149"),
    150: dict(it_base=1, compress=1, key="v150"),
}
TEXTURE_VERSIONS = {
    13: dict(compress=0, key="t13"),
    14: dict(compress=0, key="t14"),
}

# Kodi 主版本 -> 默认视频库版本映射（用于日志/探测缺失时的推断）
KODI_TO_VIDEO = {20: 131, 21: 131, 22: 150}
KODI_TO_TEXTURE = {20: 13, 21: 13, 22: 14}

ITEMTYPE_TABLES = {"videoversion", "videoversiontype"}

# 目标专有列填充值（SQL 表达式）
FILL_VALUES = {
    "movie.originalLanguage":          "NULL",
    "seasons.plot":                    "NULL",
    "sets.strOriginalSet":             "{src:strSet}",
    "tvshow.originalLanguage":         "NULL",
    "tvshow.tagLine":                  "NULL",
    "streamdetails.strHdrDetail":      "NULL",
    "streamdetails.iSource":           "20",
    "streamdetails.iVersion":          "3",
    "streamdetails.iFlags":            "0",
    "streamdetails.strHdrTypeAlt":     "''",
    "streamdetails.strDvProfile":      "''",
    "streamdetails.strAudioProfile":   "NULL",
    "streamdetails.iAudioObjects":          "NULL",
    "streamdetails.iAudioObjectChannels":   "NULL",
    "streamdetails.iAudioBedChannels":      "NULL",
    "texture.lastlibrarycheck":        "NULL",
}
FILTERTV_INIT = (
    "INSERT INTO filtertv_exec_flag (view_version, exec_flag, exec_time) "
    "VALUES ('tvshow_view_v1.0', 2, datetime('now'))"
)


def q(name):
    return '"' + str(name).replace('"', '""') + '"'


def uri_ro(path):
    return "file:" + os.path.abspath(path).replace("\\", "/") + "?mode=ro"


def detect_video_version(db_path):
    """读取视频库 version 表，返回 idVersion；失败返回 None"""
    try:
        con = sqlite3.connect(uri_ro(db_path), uri=True)
        v = con.execute("SELECT idVersion FROM version LIMIT 1").fetchone()
        con.close()
        return int(v[0]) if v else None
    except Exception:
        return None


def detect_texture_version(db_path):
    """读取纹理库 version 表，返回 idVersion；失败返回 None"""
    return detect_video_version(db_path)


def _schema_statements(version):
    """返回目标版本的 schema SQL 列表（按依赖顺序）"""
    info = VIDEO_VERSIONS.get(version)
    if not info:
        raise ValueError("不支持的视频库版本: %s" % version)
    return [sql for typ, name, sql in VIDEO_SCHEMAS[info["key"]]]


def _table_columns(con, table):
    return [r[1] for r in con.execute("PRAGMA table_info(%s)" % q(table)).fetchall()]


def convert_video(src_path, dst_path, target_version, progress=None):
    """
    把任意支持的视频库转换为 target_version 格式，写入 dst_path。
    progress: 可选回调 progress(pct, message)
    返回 dict 统计信息
    """
    target_version = int(target_version)
    if target_version not in VIDEO_VERSIONS:
        raise ValueError("不支持的目标视频库版本: %s" % target_version)
    src_version = detect_video_version(src_path)
    if src_version is None:
        raise ValueError("无法识别源视频库版本: %s" % src_path)
    if src_version not in VIDEO_VERSIONS:
        raise ValueError("源视频库版本 %s 不在支持列表" % src_version)
    if os.path.abspath(src_path) == os.path.abspath(dst_path):
        raise ValueError("源与目标路径不能相同")

    def rep(pct, msg):
        if progress:
            progress(pct, msg)

    cfg = VIDEO_VERSIONS[target_version]
    it_base = cfg["it_base"]
    src_base = VIDEO_VERSIONS[src_version]["it_base"]
    it_shift = it_base - src_base

    rep(5, "重建目标 schema (MyVideos%d)" % target_version)
    if os.path.exists(dst_path):
        os.remove(dst_path)
    dst = sqlite3.connect(dst_path)
    for sql in _schema_statements(target_version):
        dst.execute(sql)

    src = sqlite3.connect(uri_ro(src_path), uri=True)
    dst.execute("ATTACH DATABASE ? AS src", (os.path.abspath(src_path),))

    target_tables = [r[0] for r in dst.execute(
        "SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
    total = len(target_tables)
    stats = {"tables": {}, "backfilled": 0, "src_version": src_version,
             "target_version": target_version}

    for idx, t in enumerate(target_tables):
        rep(5 + int(85 * idx / max(total, 1)), "迁移表 %s" % t)
        if t == "version":
            continue
        dst_cols = _table_columns(dst, t)
        try:
            src_cols = _table_columns(src, t)
        except Exception:
            src_cols = []
        common = [c for c in dst_cols if c in src_cols]

        selects, insert_cols = [], []
        for c in common:
            if t in ITEMTYPE_TABLES and c == "itemType" and it_shift:
                selects.append("CASE WHEN %s IS NULL THEN NULL ELSE MAX(%s+%d,0) END"
                               % (q(c), q(c), it_shift))
            else:
                selects.append(q(c))
            insert_cols.append(c)
        for c in dst_cols:
            if c in common:
                continue
            expr = FILL_VALUES.get("%s.%s" % (t, c))
            if expr is not None:
                m = re.fullmatch(r"\{src:([A-Za-z_][A-Za-z0-9_]*)\}", expr)
                if m:
                    expr = (q(t) + "." + q(m.group(1))) if m.group(1) in src_cols else "NULL"
                selects.append(expr)
                insert_cols.append(c)
        if not insert_cols:
            continue
        sql = "INSERT INTO %s (%s) SELECT %s FROM src.%s" % (
            q(t), ", ".join(q(c) for c in insert_cols),
            ", ".join(selects), q(t))
        try:
            dst.execute(sql)
        except Exception:
            # 单表失败不影响整体（例如源库缺表）
            dst.rollback()
        stats["tables"][t] = dst.execute(
            "SELECT count(*) FROM %s" % q(t)).fetchone()[0]

    rep(92, "补全默认视频版本")
    if "videoversion" in target_tables and "movie" in target_tables:
        for id_movie, id_file in src.execute("SELECT idMovie, idFile FROM movie").fetchall():
            has = dst.execute(
                "SELECT 1 FROM videoversion WHERE idMedia=? AND media_type='movie' AND itemType=?",
                (id_movie, it_base)).fetchone()
            if not has and id_file is not None:
                used = dst.execute("SELECT 1 FROM videoversion WHERE idFile=?", (id_file,)).fetchone()
                if not used:
                    dst.execute(
                        "INSERT INTO videoversion (idFile,idMedia,media_type,itemType,idType) "
                        "VALUES (?,?,'movie',?,40400)", (id_file, id_movie, it_base))
                    stats["backfilled"] += 1

    if target_version in (149, 150) and src_version == 131 and "filtertv_exec_flag" in target_tables:
        dst.execute(FILTERTV_INIT)

    dst.execute("DELETE FROM version")
    dst.execute("INSERT INTO version (idVersion, iCompressCount) VALUES (?, ?)",
                (target_version, cfg["compress"]))
    dst.commit()

    # 对齐 schema_version（取模板无法直接获得，用版本特定经验值；非关键）
    dst.close()
    src.close()

    rep(98, "校验完整性")
    chk = sqlite3.connect(uri_ro(dst_path), uri=True)
    integrity = chk.execute("PRAGMA integrity_check").fetchone()[0]
    chk.close()
    stats["integrity"] = integrity
    rep(100, "转换完成")
    return stats


def _texture_schema_statements(version):
    info = TEXTURE_VERSIONS.get(version)
    if not info:
        raise ValueError("不支持的纹理库版本: %s" % version)
    return [s for s in TEXTURE_SCHEMAS[info["key"]] if s.strip()]


def convert_texture(src_path, dst_path, target_version, progress=None):
    """
    纹理库版本转换。13 <-> 14 仅 lastlibrarycheck 列差异。
    返回 dict 统计信息
    """
    target_version = int(target_version)
    if target_version not in TEXTURE_VERSIONS:
        raise ValueError("不支持的目标纹理库版本: %s" % target_version)
    src_version = detect_texture_version(src_path)
    if src_version is None:
        raise ValueError("无法识别源纹理库版本: %s" % src_path)
    if os.path.abspath(src_path) == os.path.abspath(dst_path):
        raise ValueError("源与目标路径不能相同")

    def rep(pct, msg):
        if progress:
            progress(pct, msg)

    rep(5, "重建纹理库 schema (Textures%d)" % target_version)
    if os.path.exists(dst_path):
        os.remove(dst_path)
    dst = sqlite3.connect(dst_path)
    for sql in _texture_schema_statements(target_version):
        dst.execute(sql)
    src = sqlite3.connect(uri_ro(src_path), uri=True)
    dst.execute("ATTACH DATABASE ? AS src", (os.path.abspath(src_path),))

    stats = {"src_version": src_version, "target_version": target_version, "tables": {}}
    for t in ("texture", "sizes", "path"):
        rep(20, "迁移表 %s" % t)
        dst_cols = _table_columns(dst, t)
        src_cols = _table_columns(src, t)
        common = [c for c in dst_cols if c in src_cols]
        selects = [q(c) for c in common]
        cols = list(common)
        for c in dst_cols:
            if c in common:
                continue
            expr = FILL_VALUES.get("%s.%s" % (t, c))
            if expr is not None:
                selects.append(expr)
                cols.append(c)
        sql = "INSERT INTO %s (%s) SELECT %s FROM src.%s" % (
            q(t), ", ".join(q(c) for c in cols),
            ", ".join(selects), q(t))
        try:
            dst.execute(sql)
            stats["tables"][t] = dst.execute(
                "SELECT count(*) FROM %s" % q(t)).fetchone()[0]
        except Exception:
            dst.rollback()
            stats["tables"][t] = 0

    dst.execute("DELETE FROM version")
    dst.execute("INSERT INTO version (idVersion,iCompressCount) VALUES (?,?)",
                (target_version, TEXTURE_VERSIONS[target_version]["compress"]))
    dst.commit()
    rep(90, "校验完整性")
    chk = sqlite3.connect(uri_ro(dst_path), uri=True)
    stats["integrity"] = chk.execute("PRAGMA integrity_check").fetchone()[0]
    chk.close()
    dst.close(); src.close()
    rep(100, "纹理库转换完成")
    return stats


def infer_versions_from_kodi(kodi_major):
    """根据 Kodi 主版本推断默认视频库/纹理库版本"""
    return (KODI_TO_VIDEO.get(kodi_major, 131),
            KODI_TO_TEXTURE.get(kodi_major, 13))
