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
import xbmcvfs
import json
import os
import sqlite3
import time
import re
import sys

def log(msg, level=xbmc.LOGDEBUG):
    """输出日志到 Kodi 日志文件"""
    xbmc.log(f"[HistoryRecordScript] {msg}", level)

def get_json_path():
    """获取 lastPlayed.json 的完整路径"""
    return xbmcvfs.translatePath('special://profile/addon_data/skin.confluence.diy/lastPlayed.json')

def is_no_core():
    """
    检测当前系统是否为 No / LibreELEC 核心。
    仅检查 /etc/os-release 的 PRETTY_NAME / COREELEC_ARCH / DISTRO_ARCH 字段值。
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
                if xbmcvfs.exists(release_file):
                    with xbmcvfs.File(release_file) as f:
                        content = f.read()
            except Exception:
                content = None
        if content is None:
            return False
        if isinstance(content, bytes):
            content = content.decode('utf-8', 'ignore')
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
        _here = os.path.dirname(os.path.abspath(__file__))
        if _here and _here not in sys.path:
            sys.path.insert(0, _here)
        from kodidb import get_video_db_path as _active_video_db
        _db = _active_video_db()
        if _db:
            return _db
    except Exception:
        pass
    # 兜底：kodidb 不可用时按数字版本号（int）取最大
    try:
        _dbdir = xbmcvfs.translatePath("special://userdata/Database/")
        _, _names = xbmcvfs.listdir(_dbdir)
        _found = []
        for _n in _names:
            _m = re.match(r"^MyVideos(\d+)\.db$", _n)
            if _m:
                _found.append((int(_m.group(1)), os.path.join(_dbdir, _n)))
        if _found:
            _found.sort(reverse=True)
            return _found[0][1]
    except Exception:
        pass
    return None

def open_db():
    """打开当前活动视频库，统一超时与日志。"""
    db_path = get_db_path()
    if not db_path:
        log("Video database path not found.", xbmc.LOGWARNING)
        return None
    try:
        if not xbmcvfs.exists(db_path):
            log(f"Database file does not exist: {db_path}", xbmc.LOGWARNING)
            return None
        return sqlite3.connect(db_path, timeout=10)
    except Exception as e:
        log(f"Cannot open database: {e}", xbmc.LOGERROR)
        return None

def load_json():
    """加载 JSON 文件，如果不存在则创建并返回空列表"""
    json_path = get_json_path()
    json_dir = os.path.dirname(json_path)

    if not xbmcvfs.exists(json_dir):
        xbmcvfs.mkdirs(json_dir)

    if xbmcvfs.exists(json_path):
        try:
            with open(json_path, 'r', encoding='utf-8') as f:
                return json.load(f)
        except Exception as e:
            log(f"Error loading JSON: {e}", xbmc.LOGERROR)
    return []

def save_json(data):
    """保存数据到 JSON 文件"""
    json_path = get_json_path()
    try:
        with open(json_path, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        log("JSON file saved successfully.")
    except Exception as e:
        log(f"Error saving JSON: {e}", xbmc.LOGERROR)

def clean_old_records(data, limit):
    """按 date/time 排序，删除最早的条目，直到数量小于 limit"""
    if len(data) <= limit:
        return data
    def get_sort_key(item):
        return f"{item.get('date', '')} {item.get('time', '')}"
    data.sort(key=get_sort_key, reverse=True)
    while len(data) > limit:
        removed_item = data.pop()
        log(f"Removed old record: {removed_item.get('title')}")
    return data

def remove_title_prefix(title):
    """移除标题开头的所有 [COLOR ...]...[/COLOR] 标签前缀。"""
    if not title:
        return ""
    pattern = r'^\[COLOR[^\]]*\].*?\[/COLOR\]\s*'
    cleaned_title = title
    while re.match(r'^\[COLOR', cleaned_title):
        cleaned_title = re.sub(pattern, '', cleaned_title)
    return cleaned_title.strip()

def strip_status_suffix(title):
    """去掉 history.py 加在列表标题末尾的播放状态标记，防止回写进 JSON 反复叠加。"""
    if not title:
        return ""
    return re.sub(r'\s*\[COLOR\s+(?:yellow|green|grey|gray)\](?:未看完|播放完毕|播放时间过短)\[/COLOR\]\s*$',
                  '', title, flags=re.IGNORECASE).strip()

def resolve_file_record(conn, filename_and_path):
    """
    用「完整路径 + 文件名」精确定位 files.idFile。
    返回 (idFile, playCount)。同名文件按最长路径前缀匹配，避免串台。
    """
    if not conn or not filename_and_path:
        return None, 0
    full_path = filename_and_path.strip()
    filename = os.path.basename(full_path.rstrip('/\\'))
    if not filename:
        return None, 0
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT f.idFile, f.playCount
            FROM files f JOIN path p ON f.idPath = p.idPath
            WHERE f.strFilename = ?
            ORDER BY CASE WHEN ? LIKE p.strPath || '%' THEN 0 ELSE 1 END,
                     LENGTH(p.strPath) DESC,
                     f.lastPlayed DESC
            LIMIT 1
        """, (filename, full_path))
        row = cur.fetchone()
        if row:
            try:
                playcount = int(row[1] or 0)
            except (ValueError, TypeError):
                playcount = 0
            log(f"Resolved file: {full_path} -> idFile={row[0]}, playCount={playcount}")
            return row[0], playcount
    except Exception as e:
        log(f"resolve_file_record error: {e}", xbmc.LOGERROR)
    return None, 0

def get_file_id_from_db(filename):
    """兜底：仅按文件名查 idFile，多个时取 lastPlayed 最新的一行。"""
    conn = open_db()
    if not conn:
        return None
    try:
        cur = conn.cursor()
        cur.execute("SELECT idFile, lastPlayed FROM files WHERE strFilename = ?", (filename,))
        rows = cur.fetchall()
        if not rows:
            return None
        if len(rows) == 1:
            return rows[0][0]
        latest_time, target_id = "", None
        for row in rows:
            last_played = row[1] if row[1] else ""
            if last_played > latest_time:
                latest_time, target_id = last_played, row[0]
        return target_id
    except Exception as e:
        log(f"Database Error in get_file_id: {e}", xbmc.LOGERROR)
    finally:
        conn.close()
    return None

def get_best_bookmark(conn, idFile):
    """
    取该 idFile 下最可信的一条书签。
    CBookmark::EType: STANDARD=0, RESUME=1, EPISODE=2 —— 续播点必须是 type=1。
    同一类型有多条时取 idBookmark 最大（最后写入）的一条。
    """
    if not conn or not idFile:
        return None
    try:
        cur = conn.cursor()
        cur.execute("""
            SELECT idBookmark, timeInSeconds, totalTimeInSeconds, type
            FROM bookmark
            WHERE idFile = ? AND timeInSeconds IS NOT NULL AND totalTimeInSeconds IS NOT NULL
            ORDER BY (type = 1) DESC, idBookmark DESC
        """, (idFile,))
        return cur.fetchone()
    except Exception as e:
        log(f"get_best_bookmark error: {e}", xbmc.LOGERROR)
    return None

def dedupe_bookmarks(conn, idFile, keep_id):
    """删除同一 idFile 的旧/重复书签，只保留 keep_id 这一条。返回删除条数。"""
    if not conn or not idFile or not keep_id:
        return 0
    try:
        cur = conn.cursor()
        cur.execute("SELECT COUNT(*) FROM bookmark WHERE idFile = ? AND idBookmark != ?",
                    (idFile, keep_id))
        count = cur.fetchone()[0]
        if count:
            cur.execute("DELETE FROM bookmark WHERE idFile = ? AND idBookmark != ?",
                        (idFile, keep_id))
            conn.commit()
            log(f"Deleted {count} stale/duplicate bookmark row(s) for idFile={idFile}, "
                f"kept idBookmark={keep_id}", xbmc.LOGWARNING)
        return count
    except Exception as e:
        log(f"dedupe_bookmarks error: {e}", xbmc.LOGERROR)
        return 0

def handle_start():
    """处理带有 'start' 参数的逻辑"""
    log("Script started with 'start' parameter.")

    data = load_json()

    filename_and_path = xbmc.getInfoLabel('Player.Filenameandpath')
    if not filename_and_path:
        log("No file playing. Exiting.", xbmc.LOGWARNING)
        return

    xbmc.executebuiltin(f'Skin.SetString(historypath,{filename_and_path})')
    log(f"Set Skin.String(historypath) to: {filename_and_path}")

    try:
        limit = int(xbmc.getInfoLabel('Skin.String(historynum)'))
    except (ValueError, TypeError):
        limit = 50

    log(f"History limit: {limit}, Current entries: {len(data)}")
    data = clean_old_records(data, limit)

    is_movie = xbmc.getCondVisibility('VideoPlayer.Content(Movies)')
    is_episode = xbmc.getCondVisibility('VideoPlayer.Content(Episodes)')

    filename = xbmc.getInfoLabel('Player.Filename')
    title = strip_status_suffix(xbmc.getInfoLabel('Player.Title'))
    current_date = time.strftime("%Y-%m-%d")
    current_time = time.strftime("%H:%M:%S")

    # 记录本次播放开始时的 idFile 与 playCount，退出时用 playCount 变化判断「是否播完」
    conn = open_db()
    file_id, playcount_before = resolve_file_record(conn, filename_and_path)
    if not file_id and filename:
        file_id = get_file_id_from_db(filename)
        log(f"Fallback idFile by filename only: {file_id}", xbmc.LOGWARNING)
    if file_id:
        xbmc.executebuiltin(f'Skin.SetString(historyid,{file_id})')
        xbmc.executebuiltin(f'Skin.SetString(historyplaycount,{playcount_before})')
        log(f"Set historyid={file_id}, historyplaycount={playcount_before}")
    else:
        xbmc.executebuiltin('Skin.SetString(historyid,)')
        xbmc.executebuiltin(f'Skin.SetString(historyplaycount,{playcount_before})')
        log("Could not find file ID in database. Cleared historyid.", xbmc.LOGWARNING)
    if conn:
        conn.close()

    target_index = -1
    for i, item in enumerate(data):
        if filename_and_path in item.get('file', ''):
            target_index = i
            break

    if target_index == -1:
        if is_movie:
            new_entry = {
                "source": "电影库",
                "title": title,
                "file": filename_and_path,
                "video": filename_and_path,
                "id": int(xbmc.getInfoLabel('VideoPlayer.DBID') or 0),
                "type": "movie",
                "thumbnail": xbmc.getInfoLabel('Player.Art(poster)'),
                "fanart": xbmc.getInfoLabel('Player.Art(fanart)'),
                "show": " ",
                "season": 0,
                "episode": 0,
                "date": current_date,
                "time": current_time,
                "resume_time": "",
                "total_time": "",
                "status": "",
                "playcount_before": playcount_before,
            }
        elif is_episode:
            tvshow_poster = xbmc.getInfoLabel('Player.Art(tvshow.poster)')
            poster = xbmc.getInfoLabel('Player.Art(poster)')
            new_entry = {
                "source": "剧集库",
                "title": title,
                "file": filename_and_path,
                "video": filename_and_path,
                "TvShowDBID": int(xbmc.getInfoLabel('VideoPlayer.TvShowDBID') or 0),
                "type": "episode",
                "thumbnail": tvshow_poster if tvshow_poster else poster,
                "icon": xbmc.getInfoLabel('Player.Icon'),
                "show": xbmc.getInfoLabel('VideoPlayer.TVShowTitle'),
                "season": int(xbmc.getInfoLabel('VideoPlayer.Season') or 0),
                "episode": int(xbmc.getInfoLabel('VideoPlayer.Episode') or 0),
                "date": current_date,
                "time": current_time,
                "resume_time": "",
                "total_time": "",
                "status": "",
                "playcount_before": playcount_before,
            }
        else:
            cleaned_title = remove_title_prefix(title)
            new_entry = {
                "source": "文件",
                "title": cleaned_title,
                "file": filename_and_path,
                "video": filename_and_path,
                "id": 0,
                "type": "file",
                "thumbnail": xbmc.getInfoLabel('Player.Art(tvshow.poster)'),
                "fanart": xbmc.getInfoLabel('Player.Art(fanart)'),
                "show": xbmc.getInfoLabel('VideoPlayer.TVShowTitle'),
                "season": int(xbmc.getInfoLabel('VideoPlayer.Season') or 0),
                "episode": int(xbmc.getInfoLabel('VideoPlayer.Episode') or 0),
                "date": current_date,
                "time": current_time,
                "resume_time": "",
                "total_time": "",
                "status": "",
                "playcount_before": playcount_before,
            }
        data.insert(0, new_entry)
        log(f"Added new record: {new_entry['title']}")
    else:
        log(f"Updating existing record at index {target_index}")
        data[target_index]["date"] = current_date
        data[target_index]["time"] = current_time
        data[target_index]["title"] = (remove_title_prefix(title)
                                       if not is_movie and not is_episode else title)
        # 重新播放时先清掉上次的状态，等 exit 时再写入
        data[target_index]["status"] = ""
        data[target_index]["resume_time"] = ""
        data[target_index]["total_time"] = ""
        data[target_index]["playcount_before"] = playcount_before

    save_json(data)
    log("Script finished with 'start' parameter.")

def handle_exit():
    """处理带有 'exit' 参数的逻辑"""
    log("Script started with 'exit' parameter.")

    history_path = xbmc.getInfoLabel('Skin.String(historypath)')
    if not history_path:
        log("Skin.String(historypath) is empty. Exiting.", xbmc.LOGWARNING)
        return

    data = load_json()
    target_index = -1
    for i, item in enumerate(data):
        if history_path in item.get('file', ''):
            target_index = i
            break
    if target_index == -1:
        log("No matching entry found in JSON for exit logic.", xbmc.LOGWARNING)
        return

    # 缩短等待：Kodi 退出播放时 bookmark/playCount 通常在几百毫秒内写完，
    # 0.5 秒兼顾数据可靠性与刷新响应速度（总刷新延时目标约 1.5 秒）。
    log("Waiting 0.5 second for database update...")
    xbmc.sleep(500)

    # 先记录当前播放器状态快照（窗口关闭后这些值可能已失效）
    try:
        player_time = float(xbmc.getInfoLabel('Player.Time') or 0)
    except (ValueError, TypeError):
        player_time = 0.0
    try:
        player_duration = float(xbmc.getInfoLabel('Player.Duration') or 0)
    except (ValueError, TypeError):
        player_duration = 0.0
    log(f"Player snapshot at exit: time={player_time}, duration={player_duration}")

    conn = open_db()
    if not conn:
        return

    idFile = None
    try:
        # 按完整路径精确定位，不再用「全库 lastPlayed 最大」这种会串台的写法
        idFile, playcount_after = resolve_file_record(conn, history_path)
        hist_id = xbmc.getInfoLabel('Skin.String(historyid)')
        if not idFile and hist_id and hist_id.isdigit():
            idFile = int(hist_id)
            cur = conn.cursor()
            cur.execute("SELECT playCount FROM files WHERE idFile = ?", (idFile,))
            row = cur.fetchone()
            try:
                playcount_after = int(row[0] or 0) if row else 0
            except (ValueError, TypeError):
                playcount_after = 0
            log(f"Fallback to Skin.String(historyid)={idFile}", xbmc.LOGWARNING)
        if not idFile:
            log("No idFile resolved for played file. Cleared progress.", xbmc.LOGWARNING)
            data[target_index]["resume_time"] = ""
            data[target_index]["total_time"] = ""
            data[target_index]["status"] = "short"
            save_json(data)
            return

        # 取 type=1 的最新续播书签；顺手清理同 idFile 的旧/重复记录
        bookmark = get_best_bookmark(conn, idFile)
        if bookmark:
            dedupe_bookmarks(conn, idFile, bookmark[0])

        try:
            playcount_before = int(data[target_index].get('playcount_before', 0) or 0)
        except (ValueError, TypeError):
            playcount_before = 0

        resume_val, total_val = "", ""
        status = "short"
        if bookmark:
            time_in_seconds = float(bookmark[1] or 0)
            total_time_in_seconds = float(bookmark[2] or 0)
            log(f"Bookmark id={bookmark[0]} type={bookmark[3]} "
                f"time={time_in_seconds}, total={total_time_in_seconds}")
            # 走到片尾附近的残留书签按「播放完毕」处理，不再显示续播
            if total_time_in_seconds > 0 and time_in_seconds >= total_time_in_seconds * 0.98:
                status = "finished"
            elif time_in_seconds > 0:
                status = "resume"
                resume_val = str(time_in_seconds)
                total_val = str(total_time_in_seconds)

        if status != "resume":
            if playcount_after > playcount_before:
                status = "finished"
                log(f"playCount {playcount_before} -> {playcount_after}: marked as finished")
            elif player_time > 0 and player_duration > 0 and player_time >= player_duration * 0.95:
                status = "finished"
                log(f"Player snapshot {player_time}/{player_duration}: marked as finished")
            else:
                status = "short"
                log("No resume bookmark and playCount unchanged: playback too short")

        data[target_index]["resume_time"] = resume_val
        data[target_index]["total_time"] = total_val
        data[target_index]["status"] = status
        data[target_index]["playcount_after"] = playcount_after
        save_json(data)

        xbmc.executebuiltin(f'Skin.SetString(historystatus,{status})')
        log(f"Final status={status}, resume={resume_val}, total={total_val}")

    except Exception as e:
        log(f"Database error in exit logic: {e}", xbmc.LOGERROR)
    finally:
        conn.close()

    # 退出播放后重建播放历史列表。
    # 关键：这段逻辑放在 .py 脚本里，而不是依赖皮肤 XML 的 AlarmClock——
    # 皮肤自带的 skinupdate.py 会用 zipfile.extractall 覆盖 1080p/*.xml，
    # 一旦覆盖，XML 里的重建行就丢失（历史列表退出后只剩刚播那一项）。
    # 仅当历史列表处于激活状态时才重建，避免从电影库/剧集库播放后被强行跳转。
    try:
        plhistory_on = xbmc.getInfoLabel('Skin.String(plhistory)') == '1'
        subhistory_on = xbmc.getCondVisibility('Skin.HasSetting(subhistory)')
        if plhistory_on and not subhistory_on:
            # 闹钟名与 VideoFullScreen.xml 的 endhistory 保持一致：
            # Kodi 同名 AlarmClock 会互相覆盖，因此两处调度最终只执行一次，
            # 同时互为备份（任一处被皮肤更新覆盖不影响重建）。
            # 延时 1 秒 + history.py 末尾容器刷新 0.5 秒 ≈ 1.5 秒。
            # auto=1 让 history.py 知道这是退出后的自动刷新，需先检测媒体状态。
            xbmc.executebuiltin(
                'AlarmClock(endhistory,'
                'RunScript(special://skin/scripts/history.py,auto=1),00:00:01,silent)')
            log('Scheduled history list rebuild after playback exit (plhistory=1).')
        else:
            log(f'Skip history rebuild: plhistory={plhistory_on}, subhistory={subhistory_on}')
    except Exception as e:
        log(f'Could not schedule history rebuild: {e}', xbmc.LOGWARNING)

    log("Script finished with 'exit' parameter.")

def main():
    if len(sys.argv) < 2:
        log("Script called without arguments. Exiting.")
        return

    arg = sys.argv[1]
    if arg == 'start':
        handle_start()
    elif arg == 'exit':
        handle_exit()
    else:
        log(f"Unknown argument: {arg}. Exiting.")

if __name__ == '__main__':
    main()
