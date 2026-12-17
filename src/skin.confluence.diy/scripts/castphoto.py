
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
import xbmc
import xbmcaddon
import xbmcgui
import sqlite3
import threading
import os
import urllib.request
import urllib.parse
import ssl
import sys

def get_skin_string(key):
    """获取皮肤字符串值"""
    return xbmc.getInfoLabel(f'Skin.String({key})')

def set_skin_string(key, value):
    """设置皮肤字符串值"""
    xbmc.executebuiltin(f'Skin.SetString({key},{value})')

def get_listitem_info(info):
    """获取列表项信息"""
    return xbmc.getInfoLabel(f'ListItem.{info}')

def extract_url_from_thumb_tag(text):
    """从<thumb></thumb>标签中提取URL"""
    start_tag = "<thumb>"
    end_tag = "</thumb>"
    
    start_pos = text.find(start_tag)
    if start_pos != -1:
        start_pos += len(start_tag)
        end_pos = text.find(end_tag, start_pos)
        if end_pos != -1:
            return text[start_pos:end_pos]
    
    return text

def is_valid_network_url(url):
    """判断是否为有效的网络URL（排除本地路径误判）"""
    # 首先检查是否为本地文件路径（Windows路径特征）
    if url.replace('\\', '/').startswith(('C:', 'D:', 'E:', 'F:', 'G:', 'H:', 'I:', 'J:', 'K:', 'L:', 'M:', 'N:', 'O:', 'P:', 'Q:', 'R:', 'S:', 'T:', 'U:', 'V:', 'W:', 'X:', 'Y:', 'Z:')):
        return False
    
    # 检查是否为网络URL
    parsed = urllib.parse.urlparse(url)
    return bool(parsed.scheme and parsed.netloc)

def should_copy_to_cache(file_path):
    """判断是否需要复制文件到缓存目录"""
    path_lower = file_path.lower()
    return 'clounas' in path_lower or 'clouddrive' in path_lower or '115' in path_lower

def copy_local_file(src_path, dest_path):
    """复制本地文件到目标位置"""
    try:
        # 创建目录（如果不存在）
        directory = os.path.dirname(dest_path)
        if not os.path.exists(directory):
            os.makedirs(directory)
        
        # 复制文件
        import shutil
        shutil.copy2(src_path, dest_path)
        
        xbmc.log(f"[CastPhoto Script] Successfully copied local file: {src_path} -> {dest_path}", xbmc.LOGDEBUG)
        return True
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Copy local file Error: {str(e)} for source: {src_path}", xbmc.LOGERROR)
        return False

def download_image(url, local_path):
    """下载图片到本地"""
    try:
        # 创建目录（如果不存在）
        directory = os.path.dirname(local_path)
        if not os.path.exists(directory):
            os.makedirs(directory)
        
        # 创建请求对象并设置User-Agent
        req = urllib.request.Request(url)
        req.add_header('User-Agent', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36')
        
        # 创建SSL上下文（忽略证书验证）
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        
        # 下载图片
        response = urllib.request.urlopen(req, timeout=30, context=context)
        
        with open(local_path, 'wb') as f:
            f.write(response.read())
        
        xbmc.log(f"[CastPhoto Script] Successfully downloaded image: {url} -> {local_path}", xbmc.LOGDEBUG)
        return True
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Download Error: {str(e)} for URL: {url}", xbmc.LOGERROR)
        return False

def update_actor_art_urls(conn, actor_id, new_art_urls):
    """更新actor表中的art_urls字段"""
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE actor SET art_urls = ? WHERE actor_id = ?", (new_art_urls, actor_id))
        conn.commit()
        xbmc.log(f"[CastPhoto Script] Updated actor {actor_id} art_urls to: {new_art_urls}", xbmc.LOGDEBUG)
        return True
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Update actor art_urls Error: {str(e)}", xbmc.LOGERROR)
        return False

def upsert_actor_art(cursor, actor_id, url):
    """手动上传导演头像时同步写 art 表。

    Task1 现在以 art 表为准，若只更新 actor.art_urls，下次进入详情页
    又会被 art 表里的旧图覆盖，所以两处必须一起写。
    """
    try:
        cursor.execute(
            "SELECT art_id FROM art WHERE media_type='actor' AND media_id=? "
            "AND type='thumb'", (actor_id,))
        row = cursor.fetchone()
        if row:
            cursor.execute("UPDATE art SET url=? WHERE art_id=?", (url, row[0]))
        else:
            cursor.execute(
                "INSERT INTO art (media_id, media_type, type, url) "
                "VALUES (?, 'actor', 'thumb', ?)", (actor_id, url))
        xbmc.log(f"[CastPhoto Script] Upserted art table for actor {actor_id}: {url}", xbmc.LOGDEBUG)
        return True
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] upsert_actor_art Error: {str(e)}", xbmc.LOGERROR)
        return False


def get_table_columns(cursor, table):
    """取指定表的字段名列表（兼容不同 Kodi 版本的字段命名差异）"""
    try:
        cursor.execute("PRAGMA table_info(%s)" % table)
        return [row[1] for row in cursor.fetchall()]
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] get_table_columns({table}) Error: {str(e)}", xbmc.LOGERROR)
        return []


def fetch_director_actor_id_from_actor_link(cursor, media_type, media_id):
    """在 actor_link 表里找 role='Director' 的行，返回其 actor_id。

    Kodi 的 actor_link.role 存的是角色名，导演行固定为 'Director'
    （真机实测 actor_link 中确有 role='Director' 的记录）。
    """
    try:
        cursor.execute(
            "SELECT actor_id FROM actor_link WHERE media_type=? AND media_id=? "
            "AND role IS NOT NULL AND LOWER(TRIM(role))='director' "
            "ORDER BY COALESCE(cast_order, 9999), actor_id LIMIT 1",
            (media_type, media_id))
        row = cursor.fetchone()
        if row and row[0] is not None:
            return int(row[0])
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] actor_link query Error: {str(e)}", xbmc.LOGERROR)
    return None


def get_episode_tvshow_id(cursor, episode_id):
    """取 episode 所属 tvshow 的 idShow。

    Kodi 20/21 的 episode 表用 idShow，早期版本用 idTvshow，这里两种都兼容。
    """
    cols = get_table_columns(cursor, 'episode')
    for col in ('idTvshow', 'idShow'):
        if col not in cols:
            continue
        try:
            cursor.execute(
                "SELECT %s FROM episode WHERE idEpisode=? AND %s IS NOT NULL AND %s<>0 LIMIT 1"
                % (col, col, col), (episode_id,))
            row = cursor.fetchone()
            if row and row[0]:
                return int(row[0])
        except Exception as e:
            xbmc.log(f"[CastPhoto Script] episode.%s query Error: {str(e)}", xbmc.LOGERROR)
    return None


def fetch_actor_art_url(cursor, actor_id):
    """取 actor 在 art 表里的图片地址：优先 type='thumb'，没有则取该演员任意类型的图。"""
    try:
        cursor.execute(
            "SELECT url FROM art WHERE media_type='actor' AND media_id=? "
            "AND type='thumb' AND url IS NOT NULL AND url<>'' "
            "ORDER BY art_id LIMIT 1", (actor_id,))
        row = cursor.fetchone()
        if row and row[0]:
            return row[0].strip()
        cursor.execute(
            "SELECT url FROM art WHERE media_type='actor' AND media_id=? "
            "AND url IS NOT NULL AND url<>'' ORDER BY art_id LIMIT 1", (actor_id,))
        row = cursor.fetchone()
        if row and row[0]:
            return row[0].strip()
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] art query Error: {str(e)}", xbmc.LOGERROR)
    return ''


def resolve_director_candidates(cursor, dbtype, dbid):
    """按优先级列出导演候选 (actor_id, 来源)，供后续逐个尝试取图。

    1) director_link 表：media_id=dbid 且 media_type=dbtype
    2) actor_link 表：media_type=dbtype 且 role='Director'（方式1）
    3) actor_link 表：episode 所属 tvshow 的 media_type='tvshow' 且 role='Director'（方式2）
    """
    candidates = []

    # 1) director_link
    try:
        cursor.execute(
            "SELECT actor_id FROM director_link WHERE media_id=? AND media_type=? "
            "ORDER BY actor_id LIMIT 1", (dbid, dbtype))
        row = cursor.fetchone()
        if row and row[0] is not None:
            candidates.append((int(row[0]), 'director_link'))
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] director_link query Error: {str(e)}", xbmc.LOGERROR)

    # 2) actor_link 同级
    actor_id = fetch_director_actor_id_from_actor_link(cursor, dbtype, dbid)
    if actor_id is not None and all(actor_id != c[0] for c in candidates):
        candidates.append((actor_id, 'actor_link[%s]' % dbtype))

    # 3) episode 回溯所属 tvshow
    if dbtype == 'episode':
        show_id = get_episode_tvshow_id(cursor, dbid)
        if show_id:
            actor_id = fetch_director_actor_id_from_actor_link(cursor, 'tvshow', show_id)
            if actor_id is not None and all(actor_id != c[0] for c in candidates):
                candidates.append((actor_id, 'actor_link[tvshow=%d]' % show_id))

    return candidates


def resolve_director_actor(cursor, dbtype, dbid):
    """解析导演 actor_id（找不到返回 None）"""
    candidates = resolve_director_candidates(cursor, dbtype, dbid)
    return candidates[0][0] if candidates else None


def resolve_director_image(cursor, dbtype, dbid):
    """解析导演照片，返回 (actor_id, art_url, source)。

    按 director_link -> actor_link(同级) -> actor_link(tvshow) 依次尝试，
    取到第一张可用图片为止；都没有图片时返回首个候选 actor_id 以便取名字。
    """
    candidates = resolve_director_candidates(cursor, dbtype, dbid)
    if not candidates:
        return None, '', None

    for actor_id, source in candidates:
        art_url = fetch_actor_art_url(cursor, actor_id)
        if art_url:
            xbmc.log(f"[CastPhoto Script] Director image found via {source} (actor_id={actor_id}): {art_url}", xbmc.LOGDEBUG)
            return actor_id, art_url, source

    xbmc.log(f"[CastPhoto Script] Director actor found but no image in art table: {candidates[0]}", xbmc.LOGDEBUG)
    return candidates[0][0], '', candidates[0][1]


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
        return ('no' in lowered) or ('libreelec' in lowered)
    except Exception:
        return False


def get_db_path():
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


def execute_task1(db_path, dbtype, dbid):
    """任务1：获取导演图片信息"""
    try:
        xbmc.log(f"[CastPhoto Script] Task1 started - DBTYPE: {dbtype}, DBID: {dbid}", xbmc.LOGDEBUG)
        
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()

        # 解析导演 actor_id 与照片地址。
        # director_link 表在很多片库里是空的（真机实测 episode 类型 0 条），
        # 所以按 director_link -> actor_link(同级) -> actor_link(tvshow) 依次回退。
        actor_id, art_url, source = resolve_director_image(cursor, dbtype, dbid)
        xbmc.log(f"[CastPhoto Script] Task1 - Director resolved via {source}, actor_id={actor_id}", xbmc.LOGDEBUG)

        if not actor_id:
            conn.close()
            xbmc.log(f"[CastPhoto Script] Task1 - No director found in director_link / actor_link", xbmc.LOGDEBUG)
            return

        # 导演照片改为以 art 表为准。
        # actor.art_urls 是 scraper 写的冗余字段，常残留 https://wsrv.nl/?url=
        # 代理（真机实测 1982 条），直接喂给皮肤 <texture> 会报
        # SSL connect error(35)，导演照片全白。art 表则由 jukuposter.py
        # 统一落盘到 Thumbnails/juku_art/，是本地绝对路径，零外网依赖。
        cursor.execute("SELECT name FROM actor WHERE actor_id = ?", (actor_id,))
        name_row = cursor.fetchone()
        name = name_row[0] if name_row else None

        xbmc.log(f"[CastPhoto Script] Task1 - art table thumb: {art_url}", xbmc.LOGDEBUG)

        # 同时读旧的冗余字段做补充：jukuposter.py 也会把 actor.art_urls 落盘，
        # 偶尔 art 表那张图取不到但这里已落盘，此时优先用本地文件。
        cursor.execute("SELECT art_urls FROM actor WHERE actor_id = ?", (actor_id,))
        legacy = cursor.fetchone()
        legacy_url = extract_url_from_thumb_tag(legacy[0]).strip() if legacy and legacy[0] else ''
        xbmc.log(f"[CastPhoto Script] Task1 - actor.art_urls: {legacy_url}", xbmc.LOGDEBUG)

        # 以 art 表为主，但在两个字段里优先挑本地绝对路径（零外网依赖）
        image_url = next((u for u in (art_url, legacy_url) if u.startswith('/')), '')
        if not image_url:
            image_url = art_url or legacy_url

        if image_url:
            set_skin_string('directorimg', '1')
            xbmc.log(f"[CastPhoto Script] Task1 - Set directorimg=1", xbmc.LOGDEBUG)

            # 检查当前ListItem.Director是否为空值
            current_director = get_listitem_info('Director')
            xbmc.log(f"[CastPhoto Script] Task1 - Current ListItem.Director: '{current_director}'", xbmc.LOGDEBUG)

            if not current_director or current_director.strip() == '':
                if name:
                    set_skin_string('directorname', name)
                    xbmc.log(f"[CastPhoto Script] Task1 - Set directorname={name}", xbmc.LOGDEBUG)
                else:
                    xbmc.log(f"[CastPhoto Script] Task1 - Name field is empty, cannot set directorname", xbmc.LOGDEBUG)

            # 兼容 art 表里偶尔存在的 <thumb></thumb> 包装
            extracted_url = extract_url_from_thumb_tag(image_url)
            set_skin_string('directorurl', extracted_url)
            xbmc.log(f"[CastPhoto Script] Task1 - Set directorurl={extracted_url}", xbmc.LOGDEBUG)
        else:
            xbmc.log(f"[CastPhoto Script] Task1 - No director image found", xbmc.LOGDEBUG)
        
        conn.close()
        xbmc.log(f"[CastPhoto Script] Task1 completed", xbmc.LOGDEBUG)
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Task1 Error: {str(e)}", xbmc.LOGERROR)

def execute_task2(db_path, dbtype, dbid):
    """任务2：获取评分信息"""
    try:
        xbmc.log(f"[CastPhoto Script] Task2 started - DBTYPE: {dbtype}, DBID: {dbid}", xbmc.LOGDEBUG)
        
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # 查询rating表
        cursor.execute("SELECT rating, rating_type, media_type FROM rating WHERE media_id = ?", (dbid,))
        results = cursor.fetchall()
        
        xbmc.log(f"[CastPhoto Script] Task2 - Found {len(results)} rows in rating table", xbmc.LOGDEBUG)
        
        if not results:
            conn.close()
            xbmc.log(f"[CastPhoto Script] Task2 - No results found in rating table", xbmc.LOGDEBUG)
            return
            
        # 如果有多行，根据media_type筛选
        filtered_by_media_type = []
        if len(results) > 1:
            for row in results:
                xbmc.log(f"[CastPhoto Script] Task2 - Checking row: rating={row[0]}, rating_type={row[1]}, media_type={row[2]}", xbmc.LOGDEBUG)
                if row[2] == dbtype:
                    filtered_by_media_type.append(row)
                    xbmc.log(f"[CastPhoto Script] Task2 - Added row matching media_type", xbmc.LOGDEBUG)
        else:
            filtered_by_media_type = results
            xbmc.log(f"[CastPhoto Script] Task2 - Using single result", xbmc.LOGDEBUG)
            
        # 进一步筛选rating_type包含imdb、tomato、douban、popcorn的行
        final_results = []
        popcorn_rating = None
        for row in filtered_by_media_type:
            rating_type_lower = row[1].lower()
            if 'imdb' in rating_type_lower or 'tomato' in rating_type_lower or 'douban' in rating_type_lower or 'popcorn' in rating_type_lower:
                final_results.append(row)
                xbmc.log(f"[CastPhoto Script] Task2 - Kept row with rating_type: {row[1]}", xbmc.LOGDEBUG)
                
                # 特别处理popcorn评分
                if 'popcorn' in rating_type_lower:
                    rating_value = float(row[0])
                    if rating_value < 10:
                        popcorn_rating = round(rating_value * 10)
                        xbmc.log(f"[CastPhoto Script] Task2 - Popcorn rating < 10, multiplying by 10: {rating_value} -> {rating_value * 10}, rounded to: {popcorn_rating}", xbmc.LOGDEBUG)
                    else:
                        popcorn_rating = round(rating_value)
                        xbmc.log(f"[CastPhoto Script] Task2 - Popcorn rating >= 10, rounding directly: {rating_value}, rounded to: {popcorn_rating}", xbmc.LOGDEBUG)
        
        xbmc.log(f"[CastPhoto Script] Task2 - After filtering by rating_type, {len(final_results)} rows remain", xbmc.LOGDEBUG)
        
        # 如果最终结果大于等于一行，则设置embyrating
        if len(final_results) >= 1:
            set_skin_string('embyrating', '1')
            xbmc.log(f"[CastPhoto Script] Task2 - Set embyrating=1", xbmc.LOGDEBUG)
            
            # 处理各种评分类型
            for row in final_results:
                rating_value = float(row[0])  # 转换为浮点数
                rating_type_lower = row[1].lower()
                
                if 'imdb' in rating_type_lower:
                    # IMDB评分：保留一位小数（四舍五入）
                    imdb_rating = round(rating_value, 1)
                    set_skin_string('embyimdb', str(imdb_rating))
                    xbmc.log(f"[CastPhoto Script] Task2 - Set embyimdb={imdb_rating} (from {rating_value})", xbmc.LOGDEBUG)
                elif 'tomato' in rating_type_lower:
                    # Tomato评分：如果值小于10则乘以10再四舍五入，否则直接四舍五入
                    if rating_value < 10:
                        tomato_rating = round(rating_value * 10)
                        xbmc.log(f"[CastPhoto Script] Task2 - Tomato rating < 10, multiplying by 10: {rating_value} -> {rating_value * 10}", xbmc.LOGDEBUG)
                    else:
                        tomato_rating = round(rating_value)
                        xbmc.log(f"[CastPhoto Script] Task2 - Tomato rating >= 10, rounding directly: {rating_value}", xbmc.LOGDEBUG)
                    set_skin_string('embytomato', str(tomato_rating))
                    xbmc.log(f"[CastPhoto Script] Task2 - Set embytomato={tomato_rating} (from {rating_value})", xbmc.LOGDEBUG)
                elif 'douban' in rating_type_lower:
                    # Douban评分：保留一位小数（四舍五入）
                    douban_rating = round(rating_value, 1)
                    set_skin_string('embydouban', str(douban_rating))
                    xbmc.log(f"[CastPhoto Script] Task2 - Set embydouban={douban_rating} (from {rating_value})", xbmc.LOGDEBUG)
                # popcorn评分已经在上面处理过了
        
        # 设置popcorn评分（如果有）
        if popcorn_rating is not None:
            set_skin_string('embypopcorn', str(popcorn_rating))
            xbmc.log(f"[CastPhoto Script] Task2 - Set embypopcorn={popcorn_rating}", xbmc.LOGDEBUG)
                
        conn.close()
        xbmc.log(f"[CastPhoto Script] Task2 completed", xbmc.LOGDEBUG)
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Task2 Error: {str(e)}", xbmc.LOGERROR)

def execute_task3(db_path, dbtype, dbid):
    """任务3：获取用户评分信息"""
    try:
        xbmc.log(f"[CastPhoto Script] Task3 started - DBTYPE: {dbtype}, DBID: {dbid}", xbmc.LOGDEBUG)
        
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # 根据DBTYPE确定表名和ID字段名
        if dbtype == 'movie':
            table_name = 'movie'
            id_field = 'idMovie'
        elif dbtype == 'episode':
            table_name = 'episode'
            id_field = 'idepisode'
        elif dbtype == 'tvshow':
            table_name = 'tvshow'
            id_field = 'idshow'
        else:
            xbmc.log(f"[CastPhoto Script] Task3 - Unsupported DBTYPE: {dbtype}", xbmc.LOGDEBUG)
            conn.close()
            return
        
        # 查询对应的表
        query = f"SELECT userrating FROM {table_name} WHERE {id_field} = ?"
        cursor.execute(query, (dbid,))
        result = cursor.fetchone()
        
        if result and result[0] is not None:
            userrating_value = float(result[0])
            # 保留一位小数（四舍五入）
            formatted_userrating = round(userrating_value, 1)
            
            set_skin_string('userrating1', str(formatted_userrating))
            xbmc.log(f"[CastPhoto Script] Task3 - Set userrating1={formatted_userrating} (from {userrating_value})", xbmc.LOGDEBUG)
        else:
            xbmc.log(f"[CastPhoto Script] Task3 - No userrating found or userrating is NULL", xbmc.LOGDEBUG)
        
        conn.close()
        xbmc.log(f"[CastPhoto Script] Task3 completed", xbmc.LOGDEBUG)
    except Exception as e:
        xbmc.log(f"[CastPhoto Script] Task3 Error: {str(e)}", xbmc.LOGERROR)

def handle_director_option():
    """处理带director参数的逻辑"""
    # 获取当前项目类型
    dbtype = get_listitem_info('DBTYPE')
    xbmc.log(f"[CastPhoto Script] Director option - Current item DBTYPE: {dbtype}", xbmc.LOGDEBUG)
    
    # 检查是否为movie或episode
    if dbtype not in ['movie', 'episode', 'tvshow']:
        xbmc.log(f"[CastPhoto Script] Director option - Not a supported type (movie, episode, tvshow), exiting.", xbmc.LOGDEBUG)
        return
    
    # 获取数据库ID
    dbid = get_listitem_info('DBID')
    xbmc.log(f"[CastPhoto Script] Director option - Current item DBID: {dbid}", xbmc.LOGDEBUG)
    
    if not dbid or dbid == '':
        xbmc.log("[CastPhoto Script] Director option - No DBID found, exiting.", xbmc.LOGDEBUG)
        return
        
    try:
        dbid = int(dbid)
        xbmc.log(f"[CastPhoto Script] Director option - Parsed DBID as integer: {dbid}", xbmc.LOGDEBUG)
    except ValueError:
        xbmc.log("[CastPhoto Script] Director option - Invalid DBID, exiting.", xbmc.LOGDEBUG)
        return

    # 弹出选择窗口
    dialog = xbmcgui.Dialog()
    options = ["手动上传导演头像", "列出媒体库该导演作品"]
    selected = dialog.select("导演操作", options)
    
    if selected == 0:  # 手动上传导演头像
        # 弹出图片选择窗口
        image_path = dialog.browseSingle(1, '选择导演头像', 'pictures')
        if image_path:
            xbmc.log(f"[CastPhoto Script] Selected image: {image_path}", xbmc.LOGDEBUG)
            
            # 获取数据库路径 (使用新逻辑)
            db_path = get_db_path()
            xbmc.log(f"[CastPhoto Script] Database path: {db_path}", xbmc.LOGDEBUG)
            
            try:
                conn = sqlite3.connect(db_path)
                cursor = conn.cursor()
                
                # 查找该媒体对应的导演演员：
                # director_link 找不到时回退到 actor_link（方式1：同级 role='Director'；
                # 方式2：episode 所属 tvshow 的 role='Director'），
                # 避免重复新建 actor 记录。
                actor_id = resolve_director_actor(cursor, dbtype, dbid)
                xbmc.log(f"[CastPhoto Script] Resolved director actor_id: {actor_id}", xbmc.LOGDEBUG)

                if actor_id is not None:
                    # 情况1：找到了匹配的记录
                    xbmc.log(f"[CastPhoto Script] Found existing actor_id: {actor_id}", xbmc.LOGDEBUG)
                    
                    # 更新actor表中的art_urls字段，并同步 art 表（Task1 以 art 表为准）
                    cursor.execute("UPDATE actor SET art_urls = ? WHERE actor_id = ?", (image_path, actor_id))
                    upsert_actor_art(cursor, actor_id, image_path)
                    conn.commit()
                    xbmc.log(f"[CastPhoto Script] Updated actor {actor_id} art_urls to: {image_path}", xbmc.LOGDEBUG)
                    
                    # 设置skin string
                    set_skin_string('directorurl', image_path)
                    xbmc.log(f"[CastPhoto Script] Set Skin.SetString(directorurl, {image_path})", xbmc.LOGDEBUG)
                else:
                    # 情况2：未找到匹配的记录，需要创建新记录
                    xbmc.log(f"[CastPhoto Script] No existing record found, creating new entries", xbmc.LOGDEBUG)
                    
                    # 获取当前最大的actor_id
                    cursor.execute("SELECT MAX(actor_id) FROM actor")
                    max_id_result = cursor.fetchone()
                    if max_id_result[0] is not None:
                        new_actor_id = max_id_result[0] + 1
                    else:
                        new_actor_id = 1
                    
                    # 获取ListItem.Director的值
                    director_name = get_listitem_info('Director')
                    if not director_name or director_name.strip() == '':
                        director_name = None
                    
                    # 在actor表中插入新记录
                    cursor.execute("INSERT INTO actor (actor_id, name, art_urls) VALUES (?, ?, ?)", 
                                   (new_actor_id, director_name, image_path))
                    upsert_actor_art(cursor, new_actor_id, image_path)
                    conn.commit()
                    xbmc.log(f"[CastPhoto Script] Inserted new actor with id: {new_actor_id}, name: {director_name}, art_urls: {image_path}", xbmc.LOGDEBUG)
                    
                    # 在director_link表中插入新记录
                    cursor.execute("INSERT INTO director_link (actor_id, media_id, media_type) VALUES (?, ?, ?)",
                                   (new_actor_id, dbid, dbtype))
                    conn.commit()
                    xbmc.log(f"[CastPhoto Script] Inserted new director_link record with actor_id: {new_actor_id}, media_id: {dbid}, media_type: {dbtype}", xbmc.LOGDEBUG)
                    
                    # 设置skin string
                    set_skin_string('directorurl', image_path)
                    xbmc.log(f"[CastPhoto Script] Set Skin.SetString(directorurl, {image_path})", xbmc.LOGDEBUG)
                
                conn.close()
                xbmc.log(f"[CastPhoto Script] Director image update completed", xbmc.LOGDEBUG)
            except Exception as e:
                xbmc.log(f"[CastPhoto Script] Error updating director image: {str(e)}", xbmc.LOGERROR)
        else:
            xbmc.log(f"[CastPhoto Script] No image selected", xbmc.LOGDEBUG)
    
    elif selected == 1:  # 列出媒体库该导演作品
        xbmc.executebuiltin("SendClick(2003,13)")
        xbmc.log(f"[CastPhoto Script] Executed SendClick(2003,13)", xbmc.LOGDEBUG)

def main():
    # 检查是否有'director'参数
    if len(sys.argv) > 1 and sys.argv[1] == 'director':
        handle_director_option()
        return
    
    # 将所有相关的皮肤字符串设为空值
    xbmc.log(f"[CastPhoto Script] Initializing - clearing all skin strings", xbmc.LOGDEBUG)
    set_skin_string('directorimg', '')
    set_skin_string('directorurl', '')
    set_skin_string('embyrating', '')
    set_skin_string('embytomato', '')
    set_skin_string('embyimdb', '')
    set_skin_string('embydouban', '')
    set_skin_string('embypopcorn', '')
    set_skin_string('directorname', '')
    set_skin_string('userrating1', '')
    
    # 获取当前项目类型
    dbtype = get_listitem_info('DBTYPE')
    xbmc.log(f"[CastPhoto Script] Current item DBTYPE: {dbtype}", xbmc.LOGDEBUG)
    
    # 检查是否为movie或episode
    if dbtype not in ['movie', 'episode', 'tvshow']:
        xbmc.log(f"[CastPhoto Script] Not a supported type (movie, episode, tvshow), exiting.", xbmc.LOGDEBUG)
        return
    
    # 获取数据库ID
    dbid = get_listitem_info('DBID')
    xbmc.log(f"[CastPhoto Script] Current item DBID: {dbid}", xbmc.LOGDEBUG)
    
    if not dbid or dbid == '':
        xbmc.log("[CastPhoto Script] No DBID found, exiting.", xbmc.LOGDEBUG)
        return
        
    try:
        dbid = int(dbid)
        xbmc.log(f"[CastPhoto Script] Parsed DBID as integer: {dbid}", xbmc.LOGDEBUG)
    except ValueError:
        xbmc.log("[CastPhoto Script] Invalid DBID, exiting.", xbmc.LOGDEBUG)
        return
    
    # 数据库路径 (使用新逻辑)
    db_path = get_db_path()
    xbmc.log(f"[CastPhoto Script] Database path: {db_path}", xbmc.LOGDEBUG)
    
    # 创建线程执行三个任务
    task1_thread = threading.Thread(target=execute_task1, args=(db_path, dbtype, dbid))
    task2_thread = threading.Thread(target=execute_task2, args=(db_path, dbtype, dbid))
    task3_thread = threading.Thread(target=execute_task3, args=(db_path, dbtype, dbid))
    
    # 启动线程
    xbmc.log(f"[CastPhoto Script] Starting threads", xbmc.LOGDEBUG)
    task1_thread.start()
    task2_thread.start()
    task3_thread.start()
    
    # 等待线程完成
    task1_thread.join()
    task2_thread.join()
    task3_thread.join()
    
    xbmc.log(f"[CastPhoto Script] All tasks completed", xbmc.LOGDEBUG)

if __name__ == '__main__':
    main()