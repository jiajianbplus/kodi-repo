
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
import sys
import re
import sqlite3
import fnmatch
import shutil
import xbmc
import xbmcgui
import xbmcvfs

# ===================== 通用工具函数 =====================
def _resolve_userdata():
    """获取 special://userdata 的本地绝对路径（兼容新旧Kodi版本）"""
    try:
        return xbmcvfs.translatePath("special://userdata")
    except AttributeError:
        return xbmc.translatePath("special://userdata")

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


def get_video_db_path():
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


def get_texture_db_path():
    """[kodidb] 由统一模块解析当前活动纹理数据库（kodi.log -> 数字版本号 -> version 表校验）。"""
    try:
        import os as _os, sys as _sys
        try:
            _here = _os.path.dirname(_os.path.abspath(__file__))
        except Exception:
            _here = ""
        if _here and _here not in _sys.path:
            _sys.path.insert(0, _here)
        from kodidb import get_texture_db_path as _active_texture_db
        _db = _active_texture_db()
        if _db:
            return _db
    except Exception:
        pass
    # 兜底：kodidb 不可用时按数字版本号（int）取最大，不依赖核心类型或 mtime
    try:
        import re as _re, os as _os, xbmcvfs as _vfs
        _dbdir = _vfs.translatePath("special://userdata/Database/")
        _, _names = _vfs.listdir(_dbdir)
        _found = []
        for _n in _names:
            _m = _re.match(r"^Textures(\d+)\.db$", _n)
            if _m:
                _found.append((int(_m.group(1)), _os.path.join(_dbdir, _n)))
        if _found:
            _found.sort(reverse=True)
            return _found[0][1]
    except Exception:
        pass
    return None


def get_database_dir():
    """获取 special://userdata/Database/ 的本地绝对路径（兼容新旧Kodi版本）"""
    try:
        import xbmcvfs
        return xbmcvfs.translatePath('special://userdata/Database/')
    except Exception:
        try:
            return xbmc.translatePath('special://userdata/Database/')
        except Exception:
            return ''


def _find_latest_db(db_dir, prefix):
    """
    在数据库目录中查找修改时间最新的、以 prefix 开头的 .db 文件。
    未找到或出错时返回 None。
    """
    try:
        if not db_dir or not os.path.isdir(db_dir):
            return None
        latest_path = None
        latest_mtime = -1
        for name in os.listdir(db_dir):
            if name.startswith(prefix) and name.endswith('.db'):
                full_path = os.path.join(db_dir, name)
                if not os.path.isfile(full_path):
                    continue
                try:
                    mtime = os.path.getmtime(full_path)
                except Exception:
                    continue
                if mtime > latest_mtime:
                    latest_mtime = mtime
                    latest_path = full_path
        return latest_path
    except Exception:
        return None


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


def get_media_count(media_type):
    """获取媒体库总数（Movies/Tvshows）"""
    if media_type == "movie":
        count_str = xbmc.getInfoLabel("Window(Home).Property(Movies.Count)")
    elif media_type == "tvshow":
        count_str = xbmc.getInfoLabel("Window(Home).Property(Tvshows.Count)")
    else:
        return 0
    try:
        return int(count_str) if count_str.strip() else 0
    except ValueError:
        return 0

def show_error_dialog(msg):
    """通用错误弹窗"""
    xbmc.log(f"脚本错误: {msg}", xbmc.LOGERROR)
    xbmcgui.Dialog().ok("错误", msg)

def get_dir_size(path):
    """计算目录总大小（字节）"""
    total_size = 0
    for dirpath, _, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                if os.path.isfile(fp):
                    total_size += os.path.getsize(fp)
            except OSError:
                pass
    return total_size

def format_size(size_bytes):
    """格式化文件大小为MB或GB，保留两位小数"""
    size_mb = size_bytes / (1024 * 1024)
    if size_mb >= 1024:
        size_gb = size_mb / 1024
        return f"{size_gb:.2f} GB"
    else:
        return f"{size_mb:.2f} MB"

# ===================== 无参数 - 主选择逻辑（优化选项顺序+新增海报清理选项+新增缓存清理选项） =====================
def main_menu():
    """无参数时显示主选择菜单"""
    options = [
        "清理失效电影数据",
        "清理失效剧集数据",
        "删除重复、无效海报数据",
        "批量删除海报数据",
        "海报图片本地化",  # 新增第5个选项（索引4）
        "删除所有缓存的图片数据",          # 原第5个选项（现索引5）
        "[COLOR red]删除整个媒体库(包括所有电影/剧集)[/COLOR]"  # 原第6个选项（现索引6）
    ]
    selected = xbmcgui.Dialog().select("媒体库清理工具", options)
    
    if selected == 0:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/clearlibrary.py,movie)")
    elif selected == 1:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/clearlibrary.py,tvshow)")
    elif selected == 2:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/clearlibrary.py,poster)")
    elif selected == 3:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/deletlib.py)")
    elif selected == 5:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/clearlibrary.py,cache)")
    elif selected == 4:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/localposter.py,select)")
    elif selected == 6:
        xbmc.executebuiltin(f"RunScript(special://skin/scripts/clearlibrary.py,all)")

# ===================== movie参数 - 电影清理逻辑（原逻辑保持不变） =====================
def clean_movie_data():
    """处理movie参数：检查并删除失效电影记录"""
    db_path = get_db_path()
    if not db_path:
        show_error_dialog("未找到MyVideos数据库文件！")
        return

    has_deleted = False
    conn = None

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT idMovie, c00, strPath, strFileName FROM movie_view")
        movie_records = cursor.fetchall()
        total_movies = len(movie_records) if len(movie_records) > 0 else get_media_count("movie")
        if total_movies == 0:
            xbmcgui.Dialog().ok("提示", "电影库为空，无需检查！")
            return

        progress = xbmcgui.DialogProgress()
        progress.create("检查失效电影数据", "正在初始化检查...")
        invalid_movies = []

        for idx, (movie_id, c00, strPath, strFileName) in enumerate(movie_records):
            if progress.iscanceled():
                progress.close()
                xbmcgui.Dialog().ok("提示", "检查已取消！")
                return

            percent = int((idx + 1) / total_movies * 100)
            current_info = f"{c00} - {strPath}"
            progress_info = f"当前检查进度{percent}% - 当前检查[{idx+1}/{total_movies}]"
            progress.update(percent, f"{current_info}{chr(10)}{progress_info}")

            folder_exists = strPath and xbmcvfs.exists(strPath)
            file_exists = False

            if folder_exists and strFileName:
                full_file_path = os.path.join(strPath, strFileName)
                translated_full_path = xbmcvfs.translatePath(full_file_path)
                file_exists = xbmcvfs.exists(translated_full_path)
                
            if not folder_exists or not file_exists:
                invalid_movies.append((movie_id, c00, strPath, strFileName))

            xbmc.sleep(10)

        progress.close()

        if not invalid_movies:
            xbmcgui.Dialog().ok("完成", "未发现失效的电影数据！")
            return

        while True:
            delete_options = ["删除所有失效的电影数据"]
            for _, c00, strPath, _ in invalid_movies:
                delete_options.append(f"{c00} - {strPath}")

            if len(delete_options) == 1 and not invalid_movies:
                break

            selected_del = xbmcgui.Dialog().select("选择要删除的失效电影数据", delete_options)
            if selected_del == -1:
                break

            if selected_del == 0:
                if xbmcgui.Dialog().yesno("确认", "确定要删除所有失效的电影数据吗？该操作不可逆！"):
                    deleted_count = 0
                    for movie_id, _, _, _ in invalid_movies:
                        cursor.execute("DELETE FROM movie WHERE idMovie = ?", (movie_id,))
                        deleted_count += 1
                    conn.commit()
                    xbmcgui.Dialog().ok("完成", f"成功删除{deleted_count}条失效电影数据！")
                    invalid_movies = []
                    has_deleted = True
                else:
                    xbmcgui.Dialog().ok("提示", "批量删除已取消！")
            else:
                target_idx = selected_del - 1
                if 0 <= target_idx < len(invalid_movies):
                    movie_id, c00, strPath, _ = invalid_movies[target_idx]
                    if xbmcgui.Dialog().yesno("确认", f"确定要删除【{c00} - {strPath}】吗？该操作不可逆！"):
                        cursor.execute("DELETE FROM movie WHERE idMovie = ?", (movie_id,))
                        conn.commit()
                        xbmcgui.Dialog().ok("完成", f"成功删除：{c00} - {strPath}")
                        del invalid_movies[target_idx]
                        has_deleted = True
                    else:
                        xbmcgui.Dialog().ok("提示", "单个删除已取消！")

    except Exception as e:
        show_error_dialog(f"删除操作失败: {str(e)}")
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()
        if has_deleted:
            xbmc.executebuiltin("ReloadSkin()")
            xbmc.executebuiltin("SetFocus(9000)")
            xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)

# ===================== tvshow参数 - 剧集清理逻辑（原逻辑保持不变） =====================
def clean_tvshow_data():
    """处理tvshow参数：检查并删除失效剧集/季/单集记录"""
    db_path = get_db_path()
    if not db_path:
        show_error_dialog("未找到MyVideos数据库文件！")
        return

    has_deleted = False
    conn = None

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        cursor.execute("SELECT idShow, c00, strPath FROM tvshow_view")
        tvshow_records = cursor.fetchall()
        cursor.execute("SELECT idSeason, showTitle, name, strPath FROM season_view")
        season_records = cursor.fetchall()
        cursor.execute("SELECT idEpisode, c00, c18 FROM episode_view")
        episode_records = cursor.fetchall()
        
        total_tvshows = len(tvshow_records) + len(season_records) if (len(tvshow_records)+len(season_records))>0 else get_media_count("tvshow")
        total_episodes = len(episode_records) if len(episode_records)>0 else get_media_count("episode")
        total_items = total_tvshows + total_episodes
        if total_items == 0:
            xbmcgui.Dialog().ok("提示", "剧集库为空，无需检查！")
            return

        progress = xbmcgui.DialogProgress()
        progress.create("检查失效剧集数据", "正在初始化检查...")
        invalid_tv_data = []
        current_idx = 0

        for show_id, c00, strPath in tvshow_records:
            if progress.iscanceled():
                progress.close()
                xbmcgui.Dialog().ok("提示", "检查已取消！")
                return
            current_idx += 1
            percent = int(current_idx / total_items * 100)
            progress.update(percent, f"检查剧集：{c00} - {strPath}{chr(10)}当前检查进度{percent}% - [{current_idx}/{total_items}]")
            if strPath and not xbmcvfs.exists(strPath):
                invalid_tv_data.append(("show", show_id, f"[剧集]{c00} - {strPath}", strPath, c00, "", ""))
            xbmc.sleep(10)

        for season_id, showTitle, name, strPath in season_records:
            if progress.iscanceled():
                progress.close()
                xbmcgui.Dialog().ok("提示", "检查已取消！")
                return
            current_idx += 1
            percent = int(current_idx / total_items * 100)
            progress.update(percent, f"检查季：{showTitle} {name} - {strPath}{chr(10)}当前检查进度{percent}% - [{current_idx}/{total_items}]")
            if strPath and not xbmcvfs.exists(strPath):
                invalid_tv_data.append(("season", season_id, f"[季]{showTitle} {name} - {strPath}", strPath, showTitle, name, ""))
            xbmc.sleep(10)

        for ep_id, c00, c18 in episode_records:
            if progress.iscanceled():
                progress.close()
                xbmcgui.Dialog().ok("提示", "检查已取消！")
                return
            current_idx += 1
            percent = int(current_idx / total_items * 100)
            progress.update(percent, f"检查单集：{c00} - {c18}{chr(10)}当前检查进度{percent}% - [{current_idx}/{total_items}]")
            if c18 and not xbmcvfs.exists(c18):
                invalid_tv_data.append(("episode", ep_id, f"[单集]{c00} - {c18}", c18, "", "", c00))
            xbmc.sleep(10)

        progress.close()

        if not invalid_tv_data:
            xbmcgui.Dialog().ok("完成", "未发现失效的剧集/季/单集数据！")
            return

        while True:
            delete_options = ["删除所有失效的剧集数据"]
            for _, _, display_name, _, _, _, _ in invalid_tv_data:
                delete_options.append(display_name)

            if len(delete_options) == 1 and not invalid_tv_data:
                break

            selected_del = xbmcgui.Dialog().select("选择要删除的失效剧集/季/单集数据", delete_options)
            if selected_del == -1:
                break

            if selected_del == 0:
                if xbmcgui.Dialog().yesno("确认", "确定要删除所有失效的剧集/季/单集数据吗？该操作不可逆！"):
                    deleted_count = 0
                    for data_type, data_id, _, _, _, _, _ in invalid_tv_data:
                        if data_type == "show":
                            cursor.execute("DELETE FROM tvshow WHERE idShow = ?", (data_id,))
                        elif data_type == "season":
                            cursor.execute("DELETE FROM seasons WHERE idSeason = ?", (data_id,))
                        elif data_type == "episode":
                            cursor.execute("DELETE FROM episode WHERE idEpisode = ?", (data_id,))
                        deleted_count += 1
                    conn.commit()
                    xbmcgui.Dialog().ok("完成", f"成功删除{deleted_count}条失效剧集/季/单集数据！")
                    invalid_tv_data = []
                    has_deleted = True
                else:
                    xbmcgui.Dialog().ok("提示", "批量删除已取消！")
            else:
                target_idx = selected_del - 1
                if 0 <= target_idx < len(invalid_tv_data):
                    data_type, data_id, display_name, _, _, _, _ = invalid_tv_data[target_idx]
                    if xbmcgui.Dialog().yesno("确认", f"确定要删除【{display_name}】吗？该操作不可逆！"):
                        if data_type == "show":
                            cursor.execute("DELETE FROM tvshow WHERE idShow = ?", (data_id,))
                        elif data_type == "season":
                            cursor.execute("DELETE FROM seasons WHERE idSeason = ?", (data_id,))
                        elif data_type == "episode":
                            cursor.execute("DELETE FROM episode WHERE idEpisode = ?", (data_id,))
                        conn.commit()
                        xbmcgui.Dialog().ok("完成", f"成功删除：{display_name}")
                        del invalid_tv_data[target_idx]
                        has_deleted = True
                    else:
                        xbmcgui.Dialog().ok("提示", "单个删除已取消！")

    except Exception as e:
        show_error_dialog(f"删除操作失败: {str(e)}")
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()
        if has_deleted:
            xbmc.executebuiltin("ReloadSkin()")
            xbmc.executebuiltin("SetFocus(9000)")
            xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)

# ===================== 新增 poster参数 - 删除重复、无效海报数据逻辑 =====================
def clean_duplicate_invalid_posters():
    """处理poster参数：分三阶段清理重复和无效的海报数据"""
    db_path = get_db_path()
    if not db_path:
        show_error_dialog("未找到MyVideos数据库文件！")
        return

    conn = None
    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        
        # ================= 阶段一：处理重复数据 =================
        dup_deleted_count = 0
        
        # 查找 c22 字段内容重复的行（排除空值）
        cursor.execute("SELECT c22 FROM movie WHERE c22 IS NOT NULL AND c22 != '' GROUP BY c22 HAVING COUNT(*) > 1")
        duplicate_c22s = [row[0] for row in cursor.fetchall()]
        
        if duplicate_c22s:
            files_to_delete = set()
            
            for c22 in duplicate_c22s:
                # 获取该 c22 对应的所有 idFile
                cursor.execute("SELECT idFile FROM movie WHERE c22 = ?", (c22,))
                id_files = [row[0] for row in cursor.fetchall()]
                
                if len(id_files) > 1:
                    # 到 files 表单查找这些 idFile 的 dateAdded
                    placeholders = ','.join(['?'] * len(id_files))
                    cursor.execute(f"SELECT idFile, dateAdded FROM files WHERE idFile IN ({placeholders})", id_files)
                    file_dates = cursor.fetchall()
                    
                    # 过滤出有 dateAdded 的记录，并按时间降序排序
                    valid_files = [f for f in file_dates if f[1]]
                    if valid_files:
                        valid_files.sort(key=lambda x: x[1], reverse=True)
                        keep_id = valid_files[0][0] # 保留时间最晚的
                        
                        # 其余的加入待删除集合
                        for f_id, _ in valid_files[1:]:
                            files_to_delete.add(f_id)
                    else:
                        # 如果都没有 dateAdded，默认保留第一个，删除其他的
                        keep_id = id_files[0]
                        for f_id in id_files[1:]:
                            files_to_delete.add(f_id)
                            
            if files_to_delete:
                files_to_delete_list = list(files_to_delete)
                placeholders = ','.join(['?'] * len(files_to_delete_list))
                
                # 删除 files 表单中的重复行
                cursor.execute(f"DELETE FROM files WHERE idFile IN ({placeholders})", files_to_delete_list)
                # 删除 movie 表单中对应的行
                cursor.execute(f"DELETE FROM movie WHERE idFile IN ({placeholders})", files_to_delete_list)
                dup_deleted_count = cursor.rowcount
                
        # ================= 阶段二：处理无效数据 =================
        invalid_deleted_count = 0
        
        # 查找包含 BDMV/STREAM/数字.m2ts 的行（不区分大小写）
        cursor.execute("SELECT idFile, c22 FROM movie")
        all_movies = cursor.fetchall()
        
        # 使用正则匹配 BDMV/STREAM/数字.m2ts
        pattern = re.compile(r'BDMV/STREAM/\d+\.m2ts', re.IGNORECASE)
        invalid_id_files = []
        
        for id_file, c22 in all_movies:
            if c22 and pattern.search(c22):
                invalid_id_files.append(id_file)
                
        if invalid_id_files:
            placeholders = ','.join(['?'] * len(invalid_id_files))
            # 删除 files 表单中的无效行
            cursor.execute(f"DELETE FROM files WHERE idFile IN ({placeholders})", invalid_id_files)
            # 删除 movie 表单中对应的行
            cursor.execute(f"DELETE FROM movie WHERE idFile IN ({placeholders})", invalid_id_files)
            invalid_deleted_count = cursor.rowcount

        # 提交所有数据库更改
        conn.commit()
        
        # ================= 阶段三：结果展示 =================
        xbmcgui.Dialog().ok(
            "清理完成", 
            f"已删除重复电影海报数据 {dup_deleted_count} 部，删除无效电影海报数据 {invalid_deleted_count} 部。"
        )
        
        # 如果发生了删除操作，刷新皮肤并重置焦点
        if dup_deleted_count > 0 or invalid_deleted_count > 0:
            xbmc.executebuiltin("ReloadSkin()")
            xbmc.executebuiltin("SetFocus(9000)")
            xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)

    except Exception as e:
        show_error_dialog(f"清理重复/无效海报数据失败: {str(e)}")
        if conn:
            conn.rollback()
    finally:
        if conn:
            conn.close()

# ===================== 新增 cache参数 - 删除所有缓存的图片数据逻辑 =====================
def clean_cached_images():
    """处理cache参数：删除所有缓存的图片数据"""
    try:
        userdata_path = _resolve_userdata()
    except AttributeError:
        userdata_path = xbmc.translatePath("special://userdata")
        
    thumbnails_dir = os.path.join(userdata_path, "Thumbnails")
    database_dir = os.path.join(userdata_path, "Database")
    
    # 计算 Thumbnails 文件夹大小
    total_size = 0
    if os.path.exists(thumbnails_dir):
        total_size = get_dir_size(thumbnails_dir)
    size_str = format_size(total_size)
    
    # 弹出确认窗口
    if not xbmcgui.Dialog().yesno(
        "警告",
        "该操作将删除全部已缓存的海报图片，并且不可逆！\n 您确定要继续吗？",
        nolabel="否",
        yeslabel="是"
    ):
        main_menu()
        return
        
    # 删除 Thumbnails 文件夹下的所有文件和文件夹
    if os.path.exists(thumbnails_dir):
        for item in os.listdir(thumbnails_dir):
            item_path = os.path.join(thumbnails_dir, item)
            try:
                if os.path.isfile(item_path) or os.path.islink(item_path):
                    os.remove(item_path)
                elif os.path.isdir(item_path):
                    shutil.rmtree(item_path)
            except Exception as e:
                xbmc.log(f"删除文件/文件夹失败: {item_path}, 错误: {str(e)}", xbmc.LOGWARNING)
                
    # 删除 Database 文件夹下的 Textures*.db 文件
    if os.path.exists(database_dir):
        for filename in os.listdir(database_dir):
            if fnmatch.fnmatch(filename, 'Textures*.db'):
                file_path = os.path.join(database_dir, filename)
                try:
                    if os.path.isfile(file_path):
                        os.remove(file_path)
                except Exception as e:
                    xbmc.log(f"删除数据库文件失败: {file_path}, 错误: {str(e)}", xbmc.LOGWARNING)
                    
    # 延迟1秒
    xbmc.sleep(1000)
    
    # 刷新皮肤并重置焦点
    xbmc.executebuiltin("ReloadSkin()")
    xbmc.executebuiltin("SetFocus(9000)")
    xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)
    
    # 弹出完成确认窗口
    xbmcgui.Dialog().ok("完成", f"已删除全部已缓存的海报图片，释放系统空间 {size_str}，电影图片将显示空白，重启后会重新下载图片。")

# ===================== 原all参数 - 全量清理逻辑（原逻辑保持不变） =====================
def clean_all_library():
    """原有的全量删除媒体库逻辑"""
    has_deleted = False

    try:
        userdata_path = xbmcvfs.translatePath("special://userdata")
    except AttributeError:
        userdata_path = xbmc.translatePath("special://userdata")

    database_dir = os.path.join(userdata_path, "Database")
    source_db = xbmcvfs.translatePath("special://skin/scripts/MyVideos131.db")
    target_name = "MyVideos131.db"
    # 恢复用的目标文件名：沿用当前活动视频数据库文件名（由 kodidb 解析；source_db 仍是空库模板）
    try:
        import os as _os, sys as _sys
        _here = _os.path.dirname(_os.path.abspath(__file__))
        if _here and _here not in _sys.path:
            _sys.path.insert(0, _here)
        from kodidb import get_video_db_path as _active_video_db
        _cur = _active_video_db()
        if _cur:
            target_name = _os.path.basename(_cur)
            xbmc.log(f"clearlibrary: 恢复目标数据库 {target_name}", xbmc.LOGINFO)
    except Exception:
        pass
    target_db = os.path.join(database_dir, target_name)

    try:
        if not xbmcgui.Dialog().yesno(
            "警告",
            "该操作将删除全部的电影和剧集的海报信息，并且不可逆！\n 您确定要继续吗？",
            nolabel="我再想想",
            yeslabel="确认删除"
        ):
            xbmcgui.Dialog().ok("提示", "操作已取消")
            return

        deleted_files = []
        if os.path.exists(database_dir):
            for filename in os.listdir(database_dir):
                if "MyVideos" in filename:
                    file_path = os.path.join(database_dir, filename)
                    if os.path.isfile(file_path) and os.access(file_path, os.W_OK):
                        os.remove(file_path)
                        deleted_files.append(filename)
        
        if deleted_files:
            xbmcgui.Dialog().ok("完成", f"已成功删除以下文件：\n{chr(10).join(deleted_files)}\n\n电影和剧集海报已清除！")
            has_deleted = True
            
            if xbmcvfs.exists(source_db):
                if xbmcvfs.copy(source_db, target_db):
                    xbmc.log(f"成功复制备用数据库：{source_db} -> {target_db}", xbmc.LOGINFO)
                else:
                    xbmc.log(f"复制数据库失败：{source_db} 无法复制到 {target_db}", xbmc.LOGERROR)
            else:
                xbmc.log(f"备用数据库源文件不存在：{source_db}", xbmc.LOGERROR)
            
            xbmc.sleep(500)
            
            if xbmc.getCondVisibility("!Library.HasContent(Movies)"):
                xbmc.executebuiltin("Skin.SetString(movielib,0)")
            if xbmc.getCondVisibility("!Library.HasContent(TVShows)"):
                xbmc.executebuiltin("Skin.SetString(tvshowlib,0)")
        else:
            xbmcgui.Dialog().ok("提示", "你的媒体资料库是空的，无需进行清理。")
        
        if has_deleted:
            xbmc.executebuiltin("ReloadSkin()")
            xbmc.executebuiltin("SetFocus(9000)")
            xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)

    except Exception as e:
        xbmc.log(f"清理/复制媒体库失败: {str(e)}", xbmc.LOGERROR)
        xbmcgui.Dialog().ok("错误", f"操作失败: {str(e)}\n\n请查看Kodi日志获取详细信息")
        if has_deleted:
            xbmc.executebuiltin("ReloadSkin()")
            xbmc.executebuiltin("SetFocus(9000)")
            xbmc.log("执行ReloadSkin()后，设置焦点到9000控件", xbmc.LOGINFO)

# ===================== 主入口逻辑 =====================
if __name__ == "__main__":
    args = sys.argv[1:] if len(sys.argv) > 1 else []
    if not args:
        main_menu()
    else:
        param = args[0].lower()
        if param == "all":
            clean_all_library()
        elif param == "movie":
            clean_movie_data()
        elif param == "tvshow":
            clean_tvshow_data()
        elif param == "poster":
            clean_duplicate_invalid_posters()
        elif param == "cache":
            clean_cached_images()
        else:
            show_error_dialog(f"无效参数：{param}\n支持的参数：all/movie/tvshow/poster/cache")