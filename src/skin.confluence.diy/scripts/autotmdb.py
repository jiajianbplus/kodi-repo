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
import xbmc
# ---- 日志脱敏（防止局域网/WebDAV 路径中的用户名密码明文写入日志）----
try:
    from logmask import sanitize_credentials
except Exception:  # 兜底：模块缺失时不影响脚本原有功能
    def sanitize_credentials(text):
        return text
def _masked_log(*args, **kwargs):
    """写日志前自动脱敏路径中的用户名密码。

    用 *args/**kwargs 转发，保证 level 等参数语义与 xbmc.log 完全一致
    （xbmc.log 的默认级别为 LOGDEBUG）。
    """
    try:
        if args:
            args = (sanitize_credentials(args[0]),) + args[1:]
        elif "msg" in kwargs:
            kwargs["msg"] = sanitize_credentials(kwargs["msg"])
    except Exception:
        pass
    xbmc.log(*args, **kwargs)


def _masked_print(*args, **kwargs):
    """print 同样会被 Kodi 转发到日志，输出前先脱敏。"""
    try:
        args = tuple(sanitize_credentials(a) for a in args)
    except Exception:
        pass
    print(*args, **kwargs)

import xbmcgui
import xbmcvfs
import sqlite3
import os
import sys
import re
import shutil
import platform
import zipfile
import xml.etree.ElementTree as ET
import json
import time
import urllib.request
from urllib.parse import unquote

_SELECTED_FOLDER_PATH = None
_SELECTED_FOLDER_NAME = None

# ---- 扫描器选择 ------------------------------------------------------------
# 默认 False：保留原来的 TMDB 在线 scraper 负责「入库 + 识别片名」，
#            这样 Kodi 库里才有标准片名/年份/TMDB ID；随后由 jukuposter.py
#            拿这三项去调用巨库插件的 batch-match 匹配主站元数据大库，
#            再用主站大库记录的图片地址下图并写进本地 art 表。
#
# 不要改成 True（已在 CoreELEC / Kodi 21 真机实测）：
#   metadata.local / 空 scraper 在无 NFO 时返回空信息，Kodi 日志报
#   "No information found for item ... won't be added to the library"，
#   结果一个条目都入不了库；空 scraper 更会让 Kodi 直接跳过整个目录。
#   另外 Kodi 运行时不读 path.strSettings、也不热加载 addon settings.xml，
#   无法靠关闭 scraper 的 fetch_posters/fanart 来跳过下图。
USE_LOCAL_SCRAPER = False
SCRAPER_MOVIE = 'metadata.local' if USE_LOCAL_SCRAPER else 'metadata.tmdb.cn.optimization'
SCRAPER_TVSHOW = ('metadata.local' if USE_LOCAL_SCRAPER
                  else 'metadata.tvshows.tmdb.cn.optimization')

def get_item_folder_path():
    global _SELECTED_FOLDER_PATH
    if _SELECTED_FOLDER_PATH:
        return _SELECTED_FOLDER_PATH
    return xbmc.getInfoLabel('ListItem.FolderPath')

def get_item_folder_name():
    global _SELECTED_FOLDER_NAME
    if _SELECTED_FOLDER_NAME:
        return _SELECTED_FOLDER_NAME
    path = get_item_folder_path()
    return os.path.basename(path.rstrip(os.sep)) if path else ""

def is_item_folder():
    global _SELECTED_FOLDER_PATH
    if _SELECTED_FOLDER_PATH:
        return True
    return xbmc.getCondVisibility('ListItem.IsFolder')

def normalize_path(path):
    if not path:
        return path
    sep = os.sep
    if sep == '\\':
        path = path.replace('/', '\\')
        while '\\\\' in path:
            path = path.replace('\\\\', '\\')
    else:
        path = path.replace('\\', '/')
    if not path.endswith(sep):
        path += sep
    return path

CREDENTIAL_SCHEMES = ('dav', 'smb')
RE_URL_AUTHORITY = re.compile(
    r'^(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*)://'
    r'(?:(?P<userinfo>[^@/?#]*)@)?'
    r'(?P<host>\[[^\]]+\]|[^/?#:\s]+)'
    r'(?::(?P<port>\d+))?'
)
RE_CREDENTIALS_MASK = re.compile(r'(://)[^/@\s]+@')
_passwords_entries_cache = None

def mask_credentials(text):
    if not text:
        return text
    return RE_CREDENTIALS_MASK.sub(r'\1***@', text)

def split_url_authority(url):
    if not url:
        return None
    matched = RE_URL_AUTHORITY.match(url)
    if not matched:
        return None
    scheme = matched.group('scheme').lower()
    authority = url[:matched.end()]
    host_key = '%s://%s' % (scheme, matched.group('host').lower())
    remainder = url[matched.end():]
    return scheme, authority, host_key, remainder

def load_password_entries(force_reload=False):
    global _passwords_entries_cache
    if _passwords_entries_cache is not None and not force_reload:
        return _passwords_entries_cache

    entries = []
    passwords_file = xbmcvfs.translatePath('special://userdata/passwords.xml')

    try:
        if not xbmcvfs.exists(passwords_file):
            pass
        else:
            with xbmcvfs.File(passwords_file, 'r') as f:
                content = f.read()
            if content:
                root = ET.fromstring(content)
                pending_from = None
                pending_version = None
                for node in root.iter():
                    tag = node.tag.lower() if isinstance(node.tag, str) else ''
                    if tag not in ('from', 'to'):
                        continue
                    text = (node.text or '').strip()
                    if not text:
                        continue
                    if tag == 'from':
                        pending_from = text
                        pending_version = node.get('pathversion')
                    elif pending_from:
                        entries.append({
                            'from': pending_from,
                            'to': text,
                            'version': pending_version
                        })
                        pending_from = None
                        pending_version = None
    except Exception as e:
        _masked_log("[SmartScan] Parse passwords.xml error: %s" % str(e), xbmc.LOGWARNING)
        entries = []

    _passwords_entries_cache = entries
    return entries

def build_db_path_with_credentials(path):
    if not path:
        return None

    parts = split_url_authority(path)
    if not parts:
        return None

    scheme, _authority, host_key, remainder = parts
    if scheme not in CREDENTIAL_SCHEMES:
        return None

    candidates = []
    for entry in load_password_entries():
        from_parts = split_url_authority(entry.get('from', ''))
        if not from_parts:
            continue
        if from_parts[0] != scheme or from_parts[2] != host_key:
            continue
        to_parts = split_url_authority(entry.get('to', ''))
        if not to_parts or to_parts[0] != scheme:
            continue
        from_norm = entry['from'].rstrip('/')
        exact_hit = 2 if path.startswith(from_norm) else 1
        is_v1 = 2 if str(entry.get('version') or '') == '1' else 1
        candidates.append((exact_hit, is_v1, len(from_norm), to_parts[1]))

    if not candidates:
        return None

    candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    new_path = candidates[0][3] + remainder

    if new_path == path:
        return None

    return new_path

def is_no_core():
    """
    检测当前系统是否为 No / LibreELEC 核心。
    优化逻辑：仅检查 /etc/os-release 中 PRETTY_NAME, COREELEC_ARCH, DISTRO_ARCH 字段。
    """
    release_file = '/etc/os-release'
    content = None
    
    # 目标字段
    target_keys = {'pretty_name', 'coreelec_arch', 'distro_arch'}
    # 匹配关键词
    target_keywords = ['no', 'libreelec']

    try:
        # 1. 读取文件内容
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
            
        # 2. 解析键值对
        # os-release 格式通常为 KEY=VALUE 或 KEY="VALUE"
        parsed_values = {}
        for line in content.splitlines():
            line = line.strip()
            if not line or line.startswith('#'):
                continue
            if '=' in line:
                key, _, value = line.partition('=')
                key = key.strip().lower()
                # 去除可能的引号
                value = value.strip().strip('"').strip("'")
                if key in target_keys:
                    parsed_values[key] = value
                    
        # 3. 在指定字段的值中查找关键词
        for key, val in parsed_values.items():
            val_lower = val.lower()
            for keyword in target_keywords:
                if keyword in val_lower:
                    return True
                    
        return False
        
    except Exception:
        return False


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


def get_next_id_path(cursor):
    cursor.execute("SELECT MAX(idPath) FROM path")
    result = cursor.fetchone()
    if result[0] is not None:
        return result[0] + 1
    else:
        return 1

def upsert_path_row(cursor, folder_path, str_content, str_scraper, use_folder_names):
    # 双保险：即使某个调用点漏改，也强制走本地伪 scraper
    if USE_LOCAL_SCRAPER and str_scraper != 'metadata.local':
        str_scraper = SCRAPER_MOVIE if str_content == 'movies' else SCRAPER_TVSHOW
    # metadata.local 不需要任何设置；清掉旧 TMDB scraper 留下的 strSettings /
    # strHash，否则 Kodi 可能沿用缓存的在线刮削配置继续去外网下图。
    reset = ", strSettings=NULL, strHash=NULL" if USE_LOCAL_SCRAPER else ""
    cursor.execute("SELECT idPath FROM path WHERE strPath=?", (folder_path,))
    res = cursor.fetchone()
    if res:
        path_id = res[0]
        cursor.execute(
            "UPDATE path SET strContent=?, strScraper=?, scanRecursive=?, useFolderNames=?" +
            reset + " WHERE idPath=?",
            (str_content, str_scraper, 2147483647, use_folder_names, path_id)
        )
    else:
        path_id = get_next_id_path(cursor)
        cursor.execute(
            "INSERT INTO path (idPath, strPath, strContent, strScraper, scanRecursive, useFolderNames) VALUES (?,?,?,?,?,?)",
            (path_id, folder_path, str_content, str_scraper, 2147483647, use_folder_names)
        )

    cred_path = build_db_path_with_credentials(folder_path)
    if cred_path:
        cursor.execute("SELECT idPath FROM path WHERE strPath=?", (cred_path,))
        cred_res = cursor.fetchone()
        if cred_res:
            cursor.execute(
                "UPDATE path SET strContent=?, strScraper=?, scanRecursive=?, useFolderNames=?" +
                reset + " WHERE idPath=?",
                (str_content, str_scraper, 2147483647, use_folder_names, cred_res[0])
            )
        else:
            cred_id = get_next_id_path(cursor)
            cursor.execute(
                "INSERT INTO path (idPath, strPath, strContent, strScraper, scanRecursive, useFolderNames) VALUES (?,?,?,?,?,?)",
                (cred_id, cred_path, str_content, str_scraper, 2147483647, use_folder_names)
            )

    return path_id


def snapshot_media_ids(cursor):
    """取当前视频库三类媒体 ID 快照，用来算本次刮削真正新增了哪些条目。"""
    return {
        'movie': set(r[0] for r in cursor.execute("SELECT idMovie FROM movie")),
        'tvshow': set(r[0] for r in cursor.execute("SELECT idShow FROM tvshow")),
        'episode': set(r[0] for r in cursor.execute("SELECT idEpisode FROM episode")),
    }


def diff_media_ids(cursor, before):
    """返回相对 before 的新增 ID。只取差集，不按路径猜范围。"""
    after = snapshot_media_ids(cursor)
    return {
        'movie': sorted(after['movie'] - before.get('movie', set())),
        'tvshow': sorted(after['tvshow'] - before.get('tvshow', set())),
        'episode': sorted(after['episode'] - before.get('episode', set())),
    }


def _set_juku_props(target, new_ids=None):
    try:
        w = xbmcgui.Window(10000)
        w.setProperty('jukuposter_path', normalize_path(target) if target else '')
        # new_ids=None（旧调用/全库补图）：清空属性，jukuposter 退回路径模式。
        # 传 dict（即使为空）：明确启用 ID 模式，本次没新增就什么都不处理。
        w.setProperty('jukuposter_new_ids',
                      json.dumps(new_ids, ensure_ascii=False) if new_ids is not None else '')
        w.setProperty('jukuposter_watch_done', '')
    except Exception as e:
        _masked_log("set jukuposter props failed: %s" % e, xbmc.LOGWARNING)


def run_juku_poster(scan_path=None, new_ids=None):
    """扫描全部结束后，只下载本次新增条目的图片元数据。

    精确范围来自刮削前后的媒体 ID 差集（new_ids），不再依赖目录路径：
    单文件刮削时 os.path.dirname(file_path) 常常是父目录，按路径过滤会把
    同一父目录下的其它电影也拉进来，表现为「刮一部、全库下图」。

    注意：不要在 UpdateLibrary 的同时并行调用（--watch）。实测那样会和
    Kodi 的 scraper 抢视频库写锁，刮削会卡在某一部影片上很久，体验很差。
    所以改回「等刮削完再下图」：本脚本自带进度条
    「正在下载图片元数据，请稍侯...」和完成后的简易结果窗口。
    """
    target = scan_path or get_item_folder_path()
    _set_juku_props(target, new_ids)
    xbmc.executebuiltin('RunScript(special://skin/scripts/jukuposter.py)')


def run_juku_full_art():
    """菜单最后一项：把全库 wsrv.nl / TMDB / fanart.tv / 旧代理图片统一成巨库处理。

    前台执行：脚本会显示「正在下载图片元数据，请稍侯...」进度条（带已下载张数），
    处理完再弹一个简易结果窗口。
    """
    _set_juku_props('')
    xbmc.executebuiltin('RunScript(special://skin/scripts/jukuposter.py,--full-art)')
    try:
        xbmcgui.Dialog().notification(
            '图片补齐', '正在补齐全库图片，请稍候…',
            xbmcgui.NOTIFICATION_INFO, 3000)
    except Exception:
        pass


def wait_for_progress_dialog(scan_path=None):
    """等 Kodi 扫描进度窗口关闭（图片在调用方随后统一处理）。"""
    xbmc.sleep(2000)
    while xbmc.getCondVisibility('Window.IsVisible(extendedprogressdialog)'):
        xbmc.sleep(500)

SIZE_THRESHOLD = 20 * 1024 * 1024 * 1024

def check_use_folder_names(folder_path):
    try:
        files = xbmcvfs.listdir(folder_path)
        file_list = files[1]
        dir_list = files[0]
        
        for filename in file_list:
            full_file_path = os.path.join(folder_path, filename)
            if is_episode_filename(full_file_path):
                return True
                
        for dirname in dir_list:
            if is_season_foldername(dirname):
                return True
        return False
    except Exception as e:
        return False

def get_stack_videos_setting():
    userdata_path = xbmcvfs.translatePath('special://userdata/')
    settings_file = os.path.join(userdata_path, 'guisettings.xml')
    if not xbmcvfs.exists(settings_file):
        return None
    try:
        with xbmcvfs.File(settings_file, 'r') as f:
            content = f.read()
        if not content:
            return None
        root = ET.fromstring(content)
        for setting in root.iter('setting'):
            if setting.get('id') == 'myvideos.stackvideos':
                return setting.text.strip().lower() if setting.text else None
    except Exception as e:
        pass
    return None

def execute_json_rpc(method, params):
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params,
        "id": 1
    }
    xbmc.executeJSONRPC(json.dumps(payload))

RE_EP = re.compile(r'[eE][pP]?\s*\d+', re.IGNORECASE)
RE_CN_EP = re.compile(r'第\s*\d+\s*集', re.IGNORECASE)
RE_SEASON = re.compile(r'^season\s*\d+', re.IGNORECASE)
RE_S = re.compile(r'^[sS]\s*\d+', re.IGNORECASE)
RE_CN_SEASON = re.compile(r'^(\d+|[\u4e00-\u9fa5]+)\s*季', re.IGNORECASE)

def is_episode_filename(filepath):
    filename = os.path.basename(filepath)
    if not (RE_EP.search(filename) or RE_CN_EP.search(filename)):
        return False
    try:
        vf = xbmcvfs.File(filepath)
        file_size = vf.size()
        vf.close()
        if file_size > SIZE_THRESHOLD:
            return False
    except Exception as e:
        pass
    return True

def is_season_foldername(dirname):
    return bool(RE_SEASON.match(dirname) or RE_S.match(dirname) or RE_CN_SEASON.match(dirname))

def update_path_db_for_tvshow(folder_path, use_folder_names_val):
    db_path = get_database_path()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    folder_path = normalize_path(folder_path)
    upsert_path_row(cursor, folder_path, 'tvshows', SCRAPER_TVSHOW, use_folder_names_val)
    conn.commit()
    conn.close()

def update_path_db_for_movie(folder_path):
    db_path = get_database_path()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    folder_path = normalize_path(folder_path)
    upsert_path_row(cursor, folder_path, 'movies', SCRAPER_MOVIE, 0)
    conn.commit()
    conn.close()

def update_and_scan_tv(folder_path):
    folder_path = normalize_path(folder_path)
    db_path = get_database_path()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM tvshow")
    tv_before = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM episode")
    ep_before = cursor.fetchone()[0]
    ids_before = snapshot_media_ids(cursor)
    conn.close()

    use_folder = 1 if check_use_folder_names(folder_path) else 0
    update_path_db_for_tvshow(folder_path, use_folder)
    xbmc.executebuiltin(f'UpdateLibrary(video,{folder_path})')
    wait_for_progress_dialog(folder_path)

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM tvshow")
    tv_after = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM episode")
    ep_after = cursor.fetchone()[0]
    new_ids = diff_media_ids(cursor, ids_before)
    conn.close()
    return tv_after - tv_before, ep_after - ep_before, new_ids

def update_and_scan_movie(folder_path):
    folder_path = normalize_path(folder_path)
    db_path = get_database_path()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM movie")
    movie_before = cursor.fetchone()[0]
    ids_before = snapshot_media_ids(cursor)
    conn.close()

    update_path_db_for_movie(folder_path)
    xbmc.executebuiltin(f'UpdateLibrary(video,{folder_path})')
    wait_for_progress_dialog(folder_path)

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM movie")
    movie_after = cursor.fetchone()[0]
    new_ids = diff_media_ids(cursor, ids_before)
    conn.close()
    return movie_after - movie_before, new_ids

def build_subtree(path):
    path = normalize_path(path)
    node = {
        "path": path,
        "name": os.path.basename(path.rstrip(os.sep)),
        "has_episodes": False,
        "has_seasons": False,
        "children": []
    }
    try:
        dirs, files = xbmcvfs.listdir(path)
    except:
        return node
        
    for f in files:
        full_file_path = os.path.join(path, f)
        if is_episode_filename(full_file_path):
            node["has_episodes"] = True
            break
            
    for d in dirs:
        if is_season_foldername(d):
            node["has_seasons"] = True
            break
            
    for d in dirs:
        sub_path = os.path.join(path, d)
        child_node = build_subtree(sub_path)
        node["children"].append(child_node)
        
    return node

def process_smart_scanning():
    is_folder = is_item_folder()
    
    db_path = get_database_path()
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM tvshow")
    tv_initial = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM episode")
    ep_initial = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM movie")
    movie_initial = cursor.fetchone()[0]
    conn.close()

    if not is_folder:
        file_path = get_item_folder_path()
        if not is_episode_filename(file_path):
            process_movie_scanning()
        else:
            parent_dir = normalize_path(os.path.dirname(file_path))
            grandparent_dir = normalize_path(os.path.dirname(parent_dir.rstrip(os.sep)))
            parent_name = os.path.basename(parent_dir.rstrip(os.sep))
            
            if is_season_foldername(parent_name):
                target = grandparent_dir
            else:
                target = parent_dir
            
            added_tv, added_ep, new_ids = update_and_scan_tv(target)
            xbmcgui.Dialog().ok("剧集扫描完成", f"新增剧集 {added_tv} 部，新增单集 {added_ep} 集")
            run_juku_poster(target, new_ids)
        return

    root_path = normalize_path(get_item_folder_path())
    root_name = os.path.basename(root_path.rstrip(os.sep))
    
    if is_season_foldername(root_name):
        parent_path = normalize_path(os.path.dirname(root_path.rstrip(os.sep)))
        db_path = get_database_path()
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            use_folder_names_val = 1 if check_use_folder_names(parent_path) else 0
            upsert_path_row(cursor, parent_path, 'tvshows', SCRAPER_TVSHOW, use_folder_names_val)
            conn.commit()
            
            cursor.execute("SELECT COUNT(*) FROM tvshow")
            initial_tvshow_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM episode")
            initial_episode_count = cursor.fetchone()[0]
            ids_before = snapshot_media_ids(cursor)
            
            xbmc.executebuiltin(f'UpdateLibrary(video,{parent_path})')
            wait_for_progress_dialog(parent_path)
            
            cursor.execute("SELECT COUNT(*) FROM tvshow")
            final_tvshow_count = cursor.fetchone()[0]
            cursor.execute("SELECT COUNT(*) FROM episode")
            final_episode_count = cursor.fetchone()[0]
            new_ids = diff_media_ids(cursor, ids_before)
            
            new_tvshows_count = final_tvshow_count - initial_tvshow_count
            new_episodes_count = final_episode_count - initial_episode_count
            
            conn.close()
            xbmcgui.Dialog().ok("扫描完成", f"本次扫描新增剧集{new_tvshows_count}部，新增单集{new_episodes_count}集！")
            run_juku_poster(parent_path, new_ids)
            
        except Exception as e:
            _masked_log(f"DB Error: {str(e)}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok("错误", "数据库操作失败")
        return

    autotype_path = os.path.join(xbmcvfs.translatePath('special://userdata/addon_data/skin.confluence.diy'), 'autotype.json')
    addon_data_dir = xbmcvfs.translatePath('special://userdata/addon_data/skin.confluence.diy')
    if not xbmcvfs.exists(addon_data_dir):
        xbmcvfs.mkdirs(addon_data_dir)

    try:
        root_dirs, root_files = xbmcvfs.listdir(root_path)
        total_primary_items = len(root_dirs) + len(root_files)
    except:
        total_primary_items = 0

    progress = xbmcgui.DialogProgress()
    progress.create("智能分类处理", "正在自动分类处理文件...")
    
    full_tree = {
        "path": root_path,
        "name": root_name,
        "has_episodes": False,
        "has_seasons": False,
        "children": []
    }
    
    for f in root_files:
        full_file_path = os.path.join(root_path, f)
        if is_episode_filename(full_file_path):
            full_tree["has_episodes"] = True
            break
    for d in root_dirs:
        if is_season_foldername(d):
            full_tree["has_seasons"] = True
            break

    processed_count = 0
    all_primary_items = []
    for d in root_dirs:
        all_primary_items.append(('dir', d))
    for f in root_files:
        all_primary_items.append(('file', f))
        
    for item_type, item_name in all_primary_items:
        item_path = os.path.join(root_path, item_name)
        if item_type == 'dir':
            subtree = build_subtree(item_path)
            full_tree["children"].append(subtree)
        
        processed_count += 1
        pct = int(processed_count / total_primary_items * 100) if total_primary_items > 0 else 100
        status_msg = f"{item_name}\n[{processed_count}/{total_primary_items}]"
        progress.update(pct, status_msg)
        
    try:
        with open(autotype_path, 'w', encoding='utf-8') as f:
            json.dump(full_tree, f, ensure_ascii=False, indent=2)
    except Exception as e:
        progress.close()
        xbmcgui.Dialog().ok("错误", "无法生成目录树文件")
        return

    progress.close()

    try:
        with open(autotype_path, 'r', encoding='utf-8') as f:
            tree_data = json.load(f)
    except Exception as e:
        xbmcgui.Dialog().ok("错误", "无法读取目录树文件")
        return

    def process_tree_node_with_parent_context(node, parent_has_seasons):
        current_path = node["path"]
        has_seasons = node["has_seasons"]
        has_episodes = node["has_episodes"]
        
        if has_seasons:
            use_folder_names_val = 1 if check_use_folder_names(current_path) else 0
            update_path_db_for_tvshow(current_path, use_folder_names_val)
            return 
        
        if has_episodes:
            if parent_has_seasons:
                use_folder_names_val = 1 if check_use_folder_names(current_path) else 0
                update_path_db_for_tvshow(current_path, use_folder_names_val)
                return
            else:
                use_folder_names_val = 1 if check_use_folder_names(current_path) else 0
                update_path_db_for_tvshow(current_path, use_folder_names_val)
        
        for child in node.get("children", []):
            process_tree_node_with_parent_context(child, has_seasons)

    process_tree_node_with_parent_context(tree_data, False)

    new_ids = {'movie': [], 'tvshow': [], 'episode': []}
    if tree_data.get("has_episodes") or tree_data.get("has_seasons"):
        _added_tv, _added_ep, new_ids = update_and_scan_tv(root_path)
    else:
        _added_movie, new_ids = update_and_scan_movie(root_path)
    
    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()
    cursor.execute("SELECT COUNT(*) FROM tvshow")
    tv_final = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM episode")
    ep_final = cursor.fetchone()[0]
    cursor.execute("SELECT COUNT(*) FROM movie")
    movie_final = cursor.fetchone()[0]
    conn.close()
    
    delta_tv = tv_final - tv_initial
    delta_ep = ep_final - ep_initial
    delta_movie = movie_final - movie_initial
    
    msg = f"本次扫描新增电影 {delta_movie} 部，新增剧集 {delta_tv} 部，新增单集 {delta_ep} 集！"
    xbmcgui.Dialog().ok("扫描完成", msg)
    run_juku_poster(root_path, new_ids)

def process_movie_scanning():
    is_folder = is_item_folder()
    if is_folder:
        folder_path = normalize_path(get_item_folder_path())
        db_path = get_database_path()
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            upsert_path_row(cursor, folder_path, 'movies', SCRAPER_MOVIE, 0)
            conn.commit()
            cursor.execute("SELECT COUNT(*) FROM movie")
            initial_movie_count = cursor.fetchone()[0]
            ids_before = snapshot_media_ids(cursor)
            xbmc.executebuiltin(f'UpdateLibrary(video,{folder_path})')
            wait_for_progress_dialog(folder_path)
            cursor.execute("SELECT COUNT(*) FROM movie")
            final_movie_count = cursor.fetchone()[0]
            new_ids = diff_media_ids(cursor, ids_before)
            new_movies_count = final_movie_count - initial_movie_count
            conn.close()
            xbmcgui.Dialog().ok("扫描完成", f"本次扫描新增电影{new_movies_count}部！")
            # 刮削全部结束再下图：先弹扫描结果，用户确认后才开始下载图片
            run_juku_poster(folder_path, new_ids)
        except Exception as e:
            _masked_log(f"DB Error: {str(e)}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok("错误", "数据库操作失败")
    else:
        file_path = get_item_folder_path()
        directory_path = normalize_path(os.path.dirname(file_path))
        db_path = get_database_path()
        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            cursor.execute("SELECT idPath, strContent, strScraper, useFolderNames FROM path WHERE strPath=?", (directory_path,))
            result = cursor.fetchone()
            if result:
                upsert_path_row(cursor, directory_path, 'movies', SCRAPER_MOVIE, 0)
                conn.commit()
                
                # 在执行 Action(ContextMenu) 指令前统计行数并记下 ID 快照
                cursor.execute("SELECT COUNT(*) FROM movie")
                movie_before = cursor.fetchone()[0]
                ids_before = snapshot_media_ids(cursor)
                
                xbmc.executebuiltin('Dialog.Close(all,true)')
                xbmc.executebuiltin('Skin.SetString(strmhide,1)')
                if xbmc.getCondVisibility('Skin.HasSetting(simpletmdb)'):
                    xbmc.sleep(300)
                    xbmc.executebuiltin('Action(ContextMenu)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('setfocus(6001)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(up)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(select)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Skin.SetString(strmhide,"")')
                else:
                    xbmc.sleep(300)
                    xbmc.executebuiltin('Action(ContextMenu)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('setfocus(6000)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(up)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(select)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Skin.SetString(strmhide,"")')
            else:
                upsert_path_row(cursor, directory_path, 'movies', SCRAPER_MOVIE, 0)
                conn.commit()
                
                # 在执行 Action(ContextMenu) 指令前统计行数并记下 ID 快照
                cursor.execute("SELECT COUNT(*) FROM movie")
                movie_before = cursor.fetchone()[0]
                ids_before = snapshot_media_ids(cursor)
                
                xbmc.executebuiltin('Dialog.Close(all,true)')
                xbmc.executebuiltin('Skin.SetString(strmhide,1)')
                if xbmc.getCondVisibility('Skin.HasSetting(simpletmdb)'):
                    xbmc.sleep(300)
                    xbmc.executebuiltin('Action(ContextMenu)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('setfocus(6000)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(up)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(up)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(select)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Skin.SetString(strmhide,"")')
                else:
                    xbmc.sleep(300)
                    xbmc.executebuiltin('Action(ContextMenu)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('setfocus(6000)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(up)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Action(select)')
                    xbmc.sleep(200)
                    xbmc.executebuiltin('Skin.SetString(strmhide,"")')
            
            # 监测数据库变化
            start_time = time.time()
            timeout = 180  # 3分钟
            
            while True:
                cursor.execute("SELECT COUNT(*) FROM movie")
                current_count = cursor.fetchone()[0]
                
                if current_count == movie_before + 1:
                    break
                elif current_count != movie_before:
                    break
                    
                if time.time() - start_time > timeout:
                    break
                    
                xbmc.sleep(1000)
                
            # 只把本次真正新增的电影 ID 交给 jukuposter；
            # directory_path 在单文件刮削时常常是父目录，绝不能再按它取范围。
            new_ids = diff_media_ids(cursor, ids_before)
            conn.close()
            run_juku_poster(directory_path, new_ids)
            return
            
        except Exception as e:
            _masked_log(f"DB Error: {str(e)}", xbmc.LOGERROR)
            xbmcgui.Dialog().ok("错误", "数据库操作失败")

def process_tvshow_scanning():
    is_folder = is_item_folder()
    if not is_folder:
        xbmcgui.Dialog().ok("提示", "不支持单集文件扫描海报，请返回上级目录执行该操作！")
        show_main_menu()
        return
    folder_path = normalize_path(get_item_folder_path())
    db_path = get_database_path()
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        use_folder_names_val = 1 if check_use_folder_names(folder_path) else 0
        upsert_path_row(cursor, folder_path, 'tvshows', SCRAPER_TVSHOW, use_folder_names_val)
        conn.commit()
        cursor.execute("SELECT COUNT(*) FROM tvshow")
        initial_tvshow_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM episode")
        initial_episode_count = cursor.fetchone()[0]
        ids_before = snapshot_media_ids(cursor)
        xbmc.executebuiltin(f'UpdateLibrary(video,{folder_path})')
        wait_for_progress_dialog(folder_path)
        cursor.execute("SELECT COUNT(*) FROM tvshow")
        final_tvshow_count = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM episode")
        final_episode_count = cursor.fetchone()[0]
        new_ids = diff_media_ids(cursor, ids_before)
        new_tvshows_count = final_tvshow_count - initial_tvshow_count
        new_episodes_count = final_episode_count - initial_episode_count
        conn.close()
        xbmcgui.Dialog().ok("扫描完成", f"本次扫描新增剧集{new_tvshows_count}部，新增单集{new_episodes_count}集！")
        run_juku_poster(folder_path, new_ids)
    except Exception as e:
        _masked_log(f"DB Error: {str(e)}", xbmc.LOGERROR)
        xbmcgui.Dialog().ok("错误", "数据库操作失败")

def check_folder_scan_status():
    xbmc.executebuiltin('RunScript(special://skin/scripts/foldertmdb.py)')

def manage_poster_data():
    folder_path = get_item_folder_path()
    xbmc.executebuiltin(f'RunScript(special://skin/scripts/checkdellib.py,folder)')


# ============================================================================
# 巨库插件自动安装（菜单项：安装云大巨库插件）
#
# 设计说明（相对原始 GUI 焦点方案的改进）：
#   1. 状态判断统一走 JSON-RPC Addons.GetAddonDetails，返回 enabled/installed，
#      不依赖 $INFO[ListItem.Property(Addon.Status)] 这种本地化文本（"启用"），
#      也不依赖 Action(down) 在列表里找"巨库"——后者极易因焦点/排序变化失效。
#   2. 仓库包与插件包直接用 urllib 下载 + zipfile 解压到 special://home/addons/，
#      绕过 AddonBrowser 的界面导航；下载强制带 User-Agent，否则源站返回 403。
#   3. 启用统一走 JSON-RPC Addons.SetAddonEnabled（失败重试 3 次），
#      全程不执行任何 Action/setfocus/EnableAddon 等 GUI 指令——这些指令会
#      误作用于用户当前窗口，是"脚本运行时偶尔莫名返回"的根因，已彻底移除。
#   4. 安装等待采用"状态停滞"检测：只要状态还在变化就不算超时，只有卡死超过
#      60 秒才判定超时，正好对应需求里"变化中不超时"的要求。
# ============================================================================
JUKU_REPO_ID = 'repository.juku'
JUKU_PLUGIN_ID = 'plugin.video.juku'
JUKU_REPO_ZIP = 'https://kodi.jukuku.xyz/repository.juku-1.0.1.zip'
JUKU_MANIFEST = 'https://kodi.jukuku.xyz/zips/addons.xml'
JUKU_DATADIR = 'https://kodi.jukuku.xyz/zips/'
JUKU_UA = 'Mozilla/5.0 (X11; Linux) Kodi/21.3 CoreELEC'
JUKU_STALL_TIMEOUT = 60   # 状态卡住不变化超过 60 秒 → 超时
# 下载超时：以"数据字节停滞"为准——只要字节数还在增长就不算超时，
# 只有当连续 JUKU_DOWNLOAD_STALL_TIMEOUT 秒没有任何新字节到达时才判定超时。
JUKU_DOWNLOAD_STALL_TIMEOUT = 40

# 安装进度窗口（整个安装向导生命周期内复用）
_JUKU_PROGRESS = None
_JUKU_CANCELED = False
_MB = 1024.0 * 1024.0


def _juku_progress_create(title='安装云大巨库插件'):
    """创建模态进度窗口。创建失败不影响安装主流程。

    注意：CoreELEC/Kodi 21 的 DialogProgress.create() 只接受 1 个参数（heading），
    update() 只接受 2 个参数（percentage, line）。多行文字用 \n 拼在同一行里。
    """
    global _JUKU_PROGRESS, _JUKU_CANCELED
    _JUKU_CANCELED = False
    try:
        _JUKU_PROGRESS = xbmcgui.DialogProgress()
        _JUKU_PROGRESS.create(title)
        _juku_log('progress dialog created')
    except Exception as e:
        _juku_log('create progress failed: %s' % e, xbmc.LOGWARNING)
        _JUKU_PROGRESS = None


def _juku_progress_update(percent, text=''):
    """刷新进度窗口（百分比 + 一行文字，文字内可用 \n 换行）。返回 False 表示已取消。"""
    global _JUKU_CANCELED
    if _JUKU_PROGRESS is None:
        return not _JUKU_CANCELED
    try:
        if _JUKU_PROGRESS.iscanceled():
            _JUKU_CANCELED = True
            _juku_log('progress canceled by user', xbmc.LOGWARNING)
            return False
        _JUKU_PROGRESS.update(max(0, min(100, int(percent))), text or '')
        return True
    except Exception as e:
        _juku_log('progress update failed: %s' % e, xbmc.LOGWARNING)
        return not _JUKU_CANCELED


def _juku_progress_close():
    global _JUKU_PROGRESS
    if _JUKU_PROGRESS is not None:
        try:
            _JUKU_PROGRESS.close()
        except Exception:
            pass
        _JUKU_PROGRESS = None


def _juku_aborted():
    """在等待/循环中检测用户是否已在进度窗口点了取消。"""
    global _JUKU_CANCELED
    if _JUKU_CANCELED:
        return True
    if _JUKU_PROGRESS is not None:
        try:
            if _JUKU_PROGRESS.iscanceled():
                _JUKU_CANCELED = True
                return True
        except Exception:
            pass
    return False


def _juku_log(msg, level=None):
    if level is None:
        level = xbmc.LOGINFO
    _masked_log('[JukuInstall] %s' % msg, level)


def _juku_notify(message, title='巨库插件安装', duration=6000):
    try:
        xbmcgui.Dialog().notification(title, message, xbmcgui.NOTIFICATION_INFO, duration)
    except Exception as e:
        _juku_log('notify failed: %s' % e, xbmc.LOGWARNING)


def _juku_rpc(method, params=None):
    """调用 Kodi 内部 JSON-RPC（不依赖 HTTP 端口）。返回 result 或 None。"""
    payload = {"jsonrpc": "2.0", "method": method, "params": params or {}, "id": 1}
    try:
        resp = xbmc.executeJSONRPC(json.dumps(payload))
        data = json.loads(resp)
        if 'error' in data:
            _juku_log('rpc %s error: %s' % (method, data.get('error')), xbmc.LOGWARNING)
            return None
        return data.get('result')
    except Exception as e:
        _juku_log('rpc %s exception: %s' % (method, e), xbmc.LOGWARNING)
        return None


def _addon_details(addon_id):
    """返回 (installed, enabled)；查询失败时回退到 Skin 条件判断。"""
    # 先快速判断是否已安装：Kodi 对未安装插件查询详情会返回 Invalid params，
    # 提前短路可避免无意义的 RPC 报错日志。
    try:
        if not xbmc.getCondVisibility('System.HasAddon(%s)' % addon_id):
            return False, False
    except Exception:
        pass
    result = _juku_rpc('Addons.GetAddonDetails', {
        'addonid': addon_id,
        'properties': ['enabled', 'installed', 'version']
    })
    installed = None
    enabled = None
    if isinstance(result, dict) and 'addon' in result:
        addon = result['addon']
        installed = bool(addon.get('installed', True))
        if 'enabled' in addon:
            enabled = bool(addon['enabled'])
    # 用 Kodi 条件补足/兜底：
    #  - GetAddonDetails 对未安装插件返回 error（installed 为空）
    #  - 某些情况下禁用插件的返回会省略 enabled 字段
    try:
        installed_cond = bool(xbmc.getCondVisibility('System.HasAddon(%s)' % addon_id))
        enabled_cond = bool(xbmc.getCondVisibility('System.AddonIsEnabled(%s)' % addon_id))
        if installed is None:
            installed = installed_cond
        if enabled is None:
            enabled = enabled_cond
        # 两者不一致时以 Kodi 条件判断为准（它反映当前实时状态）
        elif enabled != enabled_cond:
            enabled = enabled_cond
    except Exception:
        installed = installed if installed is not None else False
        enabled = enabled if enabled is not None else False
    return bool(installed), bool(enabled)


def _has_addon(addon_id):
    installed, _ = _addon_details(addon_id)
    return installed


def _is_enabled(addon_id):
    _, enabled = _addon_details(addon_id)
    return enabled


def _enable_addon(addon_id):
    """启用插件：仅用 JSON-RPC，全程不触碰 GUI。

    原实现在 JSON-RPC 偶发失败时会回退到 EnableAddon builtin + setfocus(11)
    + Action(select)，这些指令会作用于当前界面，是"脚本运行时偶尔发出
    返回/选择指令"的潜在来源。真机已验证 JSON-RPC 启用稳定可靠，故改为
    纯 JSON-RPC 多次重试：既去掉所有 GUI 副作用，又更健壮。
    """
    if _is_enabled(addon_id):
        return True
    _juku_log('enable %s via JSON-RPC' % addon_id)
    for attempt in range(3):
        _juku_rpc('Addons.SetAddonEnabled', {'addonid': addon_id, 'enabled': True})
        if _is_enabled(addon_id):
            return True
        xbmc.sleep(500)
    _juku_log('enable %s failed after 3 JSON-RPC attempts' % addon_id, xbmc.LOGWARNING)
    return False


def _download_file(url, dest_path, timeout=JUKU_DOWNLOAD_STALL_TIMEOUT, label=''):
    """带 UA 下载文件；以"数据字节停滞"判定超时。成功返回 True。

    超时语义：只要还有新字节持续到达（哪怕总耗时很久）就不算超时；
    只有当连续 timeout 秒没有任何新字节到达时才中止。socket 空闲超时
    设为同一阈值，由底层 read 在停滞时抛出超时异常兜底。

    label 非空时，把累计下载字节数以 MB（两位小数）实时刷新到进度窗口。
    """
    stall = timeout
    _juku_log('downloading %s (stall timeout %ss)' % (url, stall))
    req = urllib.request.Request(url, headers={'User-Agent': JUKU_UA})
    start = time.time()
    last_progress = start
    downloaded = 0
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=stall) as resp, open(dest_path, 'wb') as fh:
            raw_len = resp.headers.get('Content-Length')
            if raw_len and raw_len.isdigit():
                total = int(raw_len)
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                last_progress = time.time()  # 收到新字节 → 重置停滞计时
                if label:
                    text = '%s\n已下载 %.2f MB' % (label, downloaded / _MB)
                    if total > 0:
                        pct = int(downloaded * 100 / total)
                    else:
                        # 无 Content-Length：用字节数驱动的环形进度，文字照常显示累计 MB
                        pct = (downloaded // (256 * 1024)) % 100
                    _juku_progress_update(pct, text)
        ok = os.path.getsize(dest_path) > 0
        if ok and label:
            _juku_progress_update(100, '%s\n已下载 %.2f MB\n下载完成，正在安装...' % (label, downloaded / _MB))
        _juku_log('download done: %s bytes = %.2f MB in %.1fs' % (
            downloaded, downloaded / _MB, time.time() - start))
        return ok
    except Exception as e:
        # 底层 recv 空闲超过阈值会抛超时（socket.timeout 是 TimeoutError 的子类）
        msg = str(e).lower()
        if isinstance(e, TimeoutError) or 'timed out' in msg or 'timeout' in msg:
            _juku_log('download stalled: no new bytes for >%ss: %s' % (stall, url), xbmc.LOGWARNING)
        else:
            _juku_log('download failed %s: %s' % (url, e), xbmc.LOGWARNING)
        return False


def _install_addon_from_zip(zip_path, addon_id):
    """安装 addon 包：解压到 special://home/addons/<addon_id>/ 并刷新列表。

    兼容两种 zip 结构：
      A) zip 自带顶层目录（repository.juku/addon.xml ...）—— 顶层名通常就是
         addon_id，直接把它解到 addons_root，必要时重命名。
      B) zip 无顶层目录（addon.xml 直接在根）—— 解到 addons_root/<addon_id>。
    """
    addons_root = xbmcvfs.translatePath('special://home/addons/')
    if not xbmcvfs.exists(addons_root):
        xbmcvfs.mkdirs(addons_root)
    target = os.path.join(addons_root, addon_id)
    try:
        with zipfile.ZipFile(zip_path, 'r') as zf:
            names = zf.namelist()
            if not names:
                return False
            # 安全性：拒绝路径穿越与绝对路径
            for name in names:
                norm = name.replace('\\', '/')
                if norm.startswith('/') or '..' in norm.split('/'):
                    _juku_log('unsafe zip entry: %s' % name, xbmc.LOGERROR)
                    return False

            parents = set(n.split('/')[0] for n in names if '/' in n)
            single_top = None
            if len(parents) == 1 and all(
                    n == next(iter(parents)) or n.startswith(next(iter(parents)) + '/')
                    for n in names):
                single_top = next(iter(parents))

            if single_top:
                # 结构 A：先解到临时目录，再把内容落到目标，避免多套一层目录
                temp = xbmcvfs.translatePath('special://temp/')
                staging = os.path.join(temp, 'juku_zip_stage_' + addon_id)
                if os.path.isdir(staging):
                    shutil.rmtree(staging)
                zf.extractall(staging)
                src = os.path.join(staging, single_top)
                if not os.path.isdir(src):
                    src = staging
                if os.path.isdir(target):
                    shutil.rmtree(target)
                shutil.move(src, target)
                shutil.rmtree(staging, ignore_errors=True)
            else:
                # 结构 B：无顶层目录，解到目标插件目录
                if os.path.isdir(target):
                    shutil.rmtree(target)
                os.makedirs(target)
                zf.extractall(target)

        ok = xbmcvfs.exists(os.path.join(target, 'addon.xml'))
        _juku_log('install %s from zip ok=%s' % (addon_id, ok))
        if ok:
            xbmc.executebuiltin('UpdateLocalAddons')
        return ok
    except Exception as e:
        _juku_log('install zip %s failed: %s' % (addon_id, e), xbmc.LOGERROR)
        return False


def _install_repository_bundle():
    """兜底：下载失败时，用皮肤内置 addon.xml + icon.png 手动建立仓库插件目录。"""
    addons_root = xbmcvfs.translatePath('special://home/addons/')
    target = os.path.join(addons_root, JUKU_REPO_ID)
    skin_res = xbmcvfs.translatePath('special://skin/resources/juku/')
    try:
        if not xbmcvfs.exists(target):
            xbmcvfs.mkdirs(target)
        for fname in ('addon.xml', 'icon.png'):
            src = os.path.join(skin_res, fname)
            if xbmcvfs.exists(src):
                with xbmcvfs.File(src, 'r') as fsrc, xbmcvfs.File(os.path.join(target, fname), 'w') as fdst:
                    fdst.write(fsrc.read())
        ok = xbmcvfs.exists(os.path.join(target, 'addon.xml'))
        _juku_log('bundle install repo ok=%s' % ok)
        if ok:
            xbmc.executebuiltin('UpdateLocalAddons')
        return ok
    except Exception as e:
        _juku_log('bundle install failed: %s' % e, xbmc.LOGERROR)
        return False


def _install_repository():
    """阶段1-情况2：下载仓库包并安装；失败或超时则走内置兜底。"""
    _juku_notify('正在安装云大佬的插件库，请等待。。。。。。')
    temp = xbmcvfs.translatePath('special://temp/')
    if not xbmcvfs.exists(temp):
        xbmcvfs.mkdirs(temp)
    zip_path = os.path.join(temp, 'repository.juku-1.0.1.zip')
    ok = False
    if _download_file(JUKU_REPO_ZIP, zip_path, JUKU_DOWNLOAD_STALL_TIMEOUT, label='正在下载巨库插件源...'):
        ok = _install_addon_from_zip(zip_path, JUKU_REPO_ID)
    if not ok:
        ok = _install_repository_bundle()
    return ok


def _pick_plugin_zip_url():
    """按架构挑选插件包地址：优先读仓库清单，失败则用已知固定地址。"""
    machine = (platform.machine() or '').lower()
    if 'aarch64' in machine or 'arm64' in machine:
        default = JUKU_DATADIR + 'plugin.video.juku/plugin.video.juku-0.81-linux-arm64.zip'
        tokens = ('aarch64', 'arm64')
    elif 'x86_64' in machine or 'amd64' in machine:
        default = JUKU_DATADIR + 'plugin.video.juku/plugin.video.juku-0.81-linux-x64.zip'
        tokens = ('x86_64', 'x64')
    else:
        default = JUKU_DATADIR + 'plugin.video.juku/plugin.video.juku-0.81-linux-arm64.zip'
        tokens = ('aarch64', 'arm64')
    try:
        req = urllib.request.Request(JUKU_MANIFEST, headers={'User-Agent': JUKU_UA})
        data = urllib.request.urlopen(req, timeout=10).read()
        root = ET.fromstring(data)
        for addon in root.findall('addon'):
            if addon.get('id') != JUKU_PLUGIN_ID:
                continue
            for ext in addon.findall('extension'):
                path_node = ext.find('path')
                plat_node = ext.find('platform')
                if path_node is None or not path_node.text:
                    continue
                plat = (plat_node.text if plat_node is not None else '').lower()
                if any(t in plat for t in tokens):
                    return JUKU_DATADIR + path_node.text.strip()
    except Exception as e:
        _juku_log('parse manifest failed, use default url: %s' % e, xbmc.LOGWARNING)
    return default


def _install_plugin():
    """阶段2-情况2：下载并安装巨库插件包。"""
    _juku_notify('正在安装云大佬的巨库插件，请等待。。。。。。')
    temp = xbmcvfs.translatePath('special://temp/')
    if not xbmcvfs.exists(temp):
        xbmcvfs.mkdirs(temp)
    zip_path = os.path.join(temp, 'plugin.video.juku.zip')
    url = _pick_plugin_zip_url()
    ok = False
    if _download_file(url, zip_path, JUKU_DOWNLOAD_STALL_TIMEOUT, label='正在下载巨库插件...'):
        ok = _install_addon_from_zip(zip_path, JUKU_PLUGIN_ID)
    return ok


def _wait_addon_enabled(addon_id, timeout=JUKU_STALL_TIMEOUT):
    """监测插件启用：状态持续变化不判超时，卡住超过 timeout 秒才判超时。"""
    _juku_log('waiting enable %s (stall timeout %ss)' % (addon_id, timeout))
    last_state = None
    last_change = time.time()
    while True:
        if _juku_aborted():
            return False
        installed, enabled = _addon_details(addon_id)
        if enabled:
            return True
        state = (installed, enabled)
        if state != last_state:
            last_state = state
            last_change = time.time()
        if time.time() - last_change > timeout:
            _juku_log('enable wait timeout (stalled): %s' % addon_id, xbmc.LOGWARNING)
            return False
        xbmc.sleep(1000)


def _stage1_ensure_repository():
    """阶段1：确保 repository.juku 已安装且已启用，成功返回 True。"""
    installed, enabled = _addon_details(JUKU_REPO_ID)
    _juku_log('stage1 repo installed=%s enabled=%s' % (installed, enabled))
    if installed:
        if enabled:
            return True
        return _enable_addon(JUKU_REPO_ID) and _wait_addon_enabled(JUKU_REPO_ID)

    if not _install_repository():
        return False
    # 等仓库插件被 Kodi 识别
    _juku_progress_update(100, '下载完成，正在安装...\n正在等待 Kodi 识别插件源')
    deadline = time.time() + JUKU_STALL_TIMEOUT
    while time.time() < deadline:
        if _juku_aborted():
            return False
        if _has_addon(JUKU_REPO_ID):
            break
        xbmc.sleep(1000)
    if not _has_addon(JUKU_REPO_ID):
        return False
    return _enable_addon(JUKU_REPO_ID) and _wait_addon_enabled(JUKU_REPO_ID)


def _stage2_ensure_plugin():
    """阶段2：返回 (status, message)，status in already/enabled/success/error。"""
    installed, enabled = _addon_details(JUKU_PLUGIN_ID)
    _juku_log('stage2 plugin installed=%s enabled=%s' % (installed, enabled))
    if installed:
        if enabled:
            return 'already', '系统中已安装巨库插件，无需重复安装。'
        if _enable_addon(JUKU_PLUGIN_ID) and _wait_addon_enabled(JUKU_PLUGIN_ID):
            return 'enabled', '系统中已启用巨库插件。'
        return 'error', '安装巨库插件错误，请重试。'

    if not _install_plugin():
        return 'error', '安装巨库插件错误，请重试。'
    # 等插件被 Kodi 识别
    _juku_progress_update(100, '下载完成，正在安装...\n正在等待 Kodi 识别插件')
    deadline = time.time() + JUKU_STALL_TIMEOUT
    seen_change = False
    last_installed = False
    last_change = time.time()
    while time.time() < deadline:
        if _juku_aborted():
            return 'error', '已取消安装。'
        cur_installed, cur_enabled = _addon_details(JUKU_PLUGIN_ID)
        if cur_installed != last_installed:
            last_installed = cur_installed
            last_change = time.time()
            seen_change = True
        if cur_installed:
            break
        if time.time() - last_change > JUKU_STALL_TIMEOUT:
            break
        xbmc.sleep(1000)
    if not _has_addon(JUKU_PLUGIN_ID):
        return 'error', '安装巨库插件错误，请重试。'

    if not _enable_addon(JUKU_PLUGIN_ID):
        return 'error', '安装巨库插件错误，请重试。'
    if not _wait_addon_enabled(JUKU_PLUGIN_ID):
        # 注意：这里绝不能发 Action(back)。本方案是纯 Python 下载/解压，
        # 没有打开 AddonBrowser 等新窗口，back 会误作用于用户当前所在窗口，
        # 造成"脚本运行时莫名返回上一级"的现象。
        return 'error', '安装巨库插件错误，请重试。'

    xbmc.sleep(1000)
    return 'success', '已成功安装启用巨库插件。'


def install_juku_wizard():
    """菜单项"安装云大巨库插件"入口：串联两阶段。

    全程显示进度窗口（含累计下载 MB），下载过程中可随时取消；
    结束时无论成功/失败/取消都先关闭进度窗口，再弹结果提示。
    """
    global _JUKU_CANCELED
    _juku_progress_create('安装云大巨库插件')
    _juku_progress_update(0, '正在检查插件状态...')
    message = ''
    try:
        if not _stage1_ensure_repository():
            message = '已取消安装。' if _JUKU_CANCELED else '安装巨库插件源失败，请检查网络后重试。'
        elif _JUKU_CANCELED:
            message = '已取消安装。'
        else:
            status, message = _stage2_ensure_plugin()
            if _JUKU_CANCELED:
                message = '已取消安装。'
    except Exception as e:
        _juku_log('wizard error: %s' % e, xbmc.LOGERROR)
        message = '已取消安装。' if _JUKU_CANCELED else '安装巨库插件错误，请重试。'
    finally:
        _juku_progress_close()
    xbmcgui.Dialog().ok('安装结果', message)


def show_main_menu():
    is_folder = is_item_folder()
    dialog = xbmcgui.Dialog()
    if is_folder:
        options = [
            "智能识别类别扫描海报",
            "以电影类别扫描海报",
            "以剧集类别扫描海报",
            "规范化重命名文件/文件夹",
            "查看本文件夹扫描情况",
            "查看/删除已刮削海报数据"
        ]
    else:
        options = [
            "智能识别类别扫描海报",
            "以电影类别扫描海报",
            "以剧集类别扫描海报",
            "规范化重命名文件/文件夹"
        ]
    # 倒数第二项：安装巨库插件源 + 巨库插件（两阶段自动安装）
    options.append("安装云大巨库插件")
    install_juku_index = len(options) - 1
    # 最后一项：不刮削、只把全库 wsrv.nl / TMDB / fanart.tv / 旧代理图片
    # 统一交给巨库处理（插件安装前刮削的存量影片也能一次补齐）
    options.append("调用巨库插件补齐全库图片")
    full_art_index = len(options) - 1
    selected = dialog.select("请选择扫描类型", options)
    if selected == install_juku_index:
        install_juku_wizard()
        return
    if selected == full_art_index:
        run_juku_full_art()
        return
    if selected == 0:
        process_smart_scanning()
    elif selected == 1:
        process_movie_scanning()
    elif selected == 2:
        process_tvshow_scanning()
    elif selected == 3:
        xbmc.executebuiltin('RunScript(special://skin/scripts/renametv.py)')
    elif selected == 4 and is_folder:
        check_folder_scan_status()
    elif selected == 5 and is_folder:
        manage_poster_data()
    else:
        return

def run_original_logic():
    show_main_menu()

def cleanup_and_exit():
    xbmc.executebuiltin('Skin.SetString(bdmvoff,"")')
    execute_json_rpc("Settings.SetSettingValue", {"setting": "myvideos.stackvideos", "value": False})

def main():
    global _SELECTED_FOLDER_PATH, _SELECTED_FOLDER_NAME
    
    if len(sys.argv) > 1 and sys.argv[1] == 'library':
        dialog = xbmcgui.Dialog()
        source_options = [
            "从挂载网盘中选择",
            "从局域网NAS/SMB/NFS/webdav路径选择"
        ]
        source_selected = dialog.select("请选择文件夹来源", source_options)
        
        if source_selected == -1:
            return
            
        selected_path = ""
        if source_selected == 0:
            selected_path = dialog.browse(0, "请选择要扫描的文件夹", 'files', '', False, False)
        elif source_selected == 1:
            selected_path = dialog.browse(0, "请选择要扫描的文件夹", '', '', False, False)
            
        if not selected_path:
            return
            
        _SELECTED_FOLDER_PATH = normalize_path(selected_path)
        _SELECTED_FOLDER_NAME = os.path.basename(_SELECTED_FOLDER_PATH.rstrip(os.sep))
        show_main_menu()
        
    elif len(sys.argv) > 1 and sys.argv[1] == 'manage':
        bdmvoff_val = xbmc.getInfoLabel('Skin.String(bdmvoff)')
        is_bdmvoff_1 = (bdmvoff_val == '1')
        stack_val = get_stack_videos_setting()
        is_stack_true = (stack_val == 'true')
        if is_bdmvoff_1:
            if is_stack_true:
                run_original_logic()
                cleanup_and_exit()
            else:
                execute_json_rpc("Settings.SetSettingValue", {"setting": "myvideos.stackvideos", "value": True})
                xbmc.sleep(300)
                xbmc.executebuiltin('Container.Refresh')
                run_original_logic()
                cleanup_and_exit()
        else:
            if is_stack_true:
                run_original_logic()
            else:
                xbmc.executebuiltin('Skin.SetString(bdmvoff,1)')
                execute_json_rpc("Settings.SetSettingValue", {"setting": "myvideos.stackvideos", "value": True})
                xbmc.sleep(300)
                xbmc.executebuiltin('Container.Refresh')
                run_original_logic()
                cleanup_and_exit()
    else:
        pass

if __name__ == "__main__":
    main()