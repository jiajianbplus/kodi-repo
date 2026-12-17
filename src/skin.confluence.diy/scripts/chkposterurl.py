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
import os
import re
import sqlite3
import xbmc
import xbmcvfs

def log(msg):
    """简单的日志记录函数"""
    xbmc.log("[ChkPosterUrl] %s" % msg, level=xbmc.LOGINFO)

def get_database_path():
    """[kodidb] 由统一模块解析当前活动视频数据库（kodi.log -> 数字版本号 -> version 表校验）。"""
    try:
        import os as _os, sys as _sys
        try:
            _here = _os.path.dirname(_os.path.abspath(__file__))
        except Exception:
            _here = ""
        if _here and _here not in _sys.path:
            _sys.path.insert(0, _here)
        from kodidb import get_video_db_path as _active_video_db
        _db = _active_video_db()
        if _db:
            return _db
    except Exception:
        pass
    # 兜底：kodidb 不可用时按数字版本号（int）取最大，不依赖前缀或 mtime
    try:
        import re as _re, os as _os, xbmcvfs as _vfs
        _dbdir = _vfs.translatePath("special://userdata/Database/")
        _, _names = _vfs.listdir(_dbdir)
        _found = []
        for _n in _names:
            _m = _re.match(r"^MyVideos(\d+)\.db$", _n)
            if _m:
                _found.append((int(_m.group(1)), _os.path.join(_dbdir, _n)))
        if _found:
            _found.sort(reverse=True)
            return _found[0][1]
    except Exception:
        pass
    return None

def is_no_core():
    """
    检测当前系统是否为 No / LibreELEC 核心。
    方法：仅检查 /etc/os-release 的 PRETTY_NAME / COREELEC_ARCH / DISTRO_ARCH 字段值是否包含 'no' 或 'libreelec'（不区分大小写），其他字段不参与判断，避免误判。
    """
    release_file = '/etc/os-release'
    content = None
    try:
        if os.path.exists(release_file):
            try:
                with open(release_file, 'rb') as f:
                    content = f.read()
            except Exception:
                content = None
        if content is None:
            try:
                import xbmcvfs
                if xbmcvfs.exists(release_file):
                    with xbmcvfs.File(release_file) as f:
                        content = f.read()
            except Exception:
                content = None
        if content is None:
            return False
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'ignore')
        # 仅在 PRETTY_NAME / COREELEC_ARCH / DISTRO_ARCH 三个字段的值中查找，
        # 其他字段（NAME / HOME_URL / BUG_REPORT_URL 等）一律不参与，避免误判
        core_fields = ('PRETTY_NAME', 'COREELEC_ARCH', 'DISTRO_ARCH')
        values = []
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, val = line.partition('=')
            if key.strip().upper() in core_fields:
                values.append(val.strip().strip('"').strip("'"))
        lowered = ' '.join(values).lower()
        # 只按独立单词匹配 no（或明确的发行版名），避免 Nova / Noto 之类误判
        return bool(re.search(r"\bno\b|libreelec|coreelec", lowered))
    except Exception:
        return False


def clean_wsrv_urls(video_db_path, texture_db_path):
    """
    清理视频数据库中的 wsrv.nl 代理链接
    """
    if not video_db_path:
        log("Video DB path is invalid. Aborting.")
        return

    log("Starting cleanup process...")
    log("Video DB: %s" % video_db_path)
    if texture_db_path:
        log("Texture DB: %s" % texture_db_path)
    else:
        log("Texture DB not found, will remove all wsrv prefixes without checking.")

    prefix = "https://wsrv.nl/?url="
    
    conn_vid = None
    conn_tex = None
    
    try:
        # 连接纹理数据库
        if texture_db_path and xbmcvfs.exists(texture_db_path):
            conn_tex = sqlite3.connect("file:%s?mode=ro" % texture_db_path, uri=True, timeout=2)
            cursor_tex = conn_tex.cursor()
        else:
            cursor_tex = None
            
        # 连接视频数据库
        conn_vid = sqlite3.connect(video_db_path)
        cursor_vid = conn_vid.cursor()

        # 1. 获取 art 表中所有以 https://wsrv.nl 开头的 url
        # 注意: art 表的主键通常是 art_id
        query_art = "SELECT art_id, url FROM art WHERE url LIKE ?"
        cursor_vid.execute(query_art, (prefix + '%',))
        rows = cursor_vid.fetchall()
        
        log("Found %d entries with wsrv.nl prefix in art table." % len(rows))
        
        updated_count = 0
        skipped_count = 0
        
        for art_id, original_url in rows:
            should_update = True
            
            if cursor_tex:
                # 检查该完整 URL 是否存在于 texture 表的 url 字段中
                try:
                    # texture 表结构: id, url, ...
                    cursor_tex.execute("SELECT 1 FROM texture WHERE url = ?", (original_url,))
                    exists_in_texture = cursor_tex.fetchone()
                    
                    if exists_in_texture:
                        # 如果找到了，无需操作
                        skipped_count += 1
                        should_update = False
                except Exception as e:
                    log("Error querying texture DB: %s" % str(e))
            
            if should_update:
                # 如果没找到或者没有纹理库，删除前缀
                if original_url.startswith(prefix):
                    new_url = original_url[len(prefix):]
                    
                    # 更新视频数据库，使用 art_id
                    update_query = "UPDATE art SET url = ? WHERE art_id = ?"
                    cursor_vid.execute(update_query, (new_url, art_id))
                    updated_count += 1
                    
        # 提交更改
        conn_vid.commit()
        
        log("Cleanup finished. Updated: %d, Skipped (found in texture): %d" % (updated_count, skipped_count))

    except Exception as e:
        log("Error during database operation: %s" % str(e))
    finally:
        if conn_tex: conn_tex.close()
        if conn_vid: conn_vid.close()

def main():
    log("Script started.")

    # 视频库与纹理库都由 kodidb 按当前活动版本定位，不再依赖核心类型猜测
    video_db_path = get_database_path()
    texture_db_path = None
    try:
        import os as _os, sys as _sys
        try:
            _here = _os.path.dirname(_os.path.abspath(__file__))
        except Exception:
            _here = ""
        if _here and _here not in _sys.path:
            _sys.path.insert(0, _here)
        from kodidb import get_texture_db_path as _active_texture_db
        texture_db_path = _active_texture_db()
    except Exception as e:
        log("kodidb unavailable for texture DB: %s" % e)

    if not texture_db_path:
        # 兜底：数字版本号（int）最大，不用 Textures13/14 前缀或 mtime
        try:
            _dbdir = xbmcvfs.translatePath("special://userdata/Database/")
            _, _names = xbmcvfs.listdir(_dbdir)
            _found = []
            for _n in _names:
                _m = re.match(r"^Textures(\d+)\.db$", _n)
                if _m:
                    _found.append((int(_m.group(1)), os.path.join(_dbdir, _n)))
            if _found:
                _found.sort(reverse=True)
                texture_db_path = _found[0][1]
        except Exception as e:
            log("Texture DB fallback failed: %s" % e)

    log("Video DB: %s" % (video_db_path or "NOT_FOUND"))
    log("Texture DB: %s" % (texture_db_path or "NOT_FOUND"))

    # 虚拟路径用 xbmcvfs 判断存在性更可靠
    if texture_db_path and not xbmcvfs.exists(texture_db_path):
        log("Texture database not found: %s" % texture_db_path)
        texture_db_path = None

    if video_db_path:
        clean_wsrv_urls(video_db_path, texture_db_path)
    else:
        log("Could not find video database. Exiting.")

if __name__ == '__main__':
    main()