#!/usr/bin/env python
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
"""
KODI智能播放控制脚本
支持数据库查询和文件系统查找两种方式
优化版本：确保执行播放后立即退出，不影响其他脚本
优化逻辑：在播放新内容前先停止当前播放
修复问题：优先选择相同扩展名的视频文件，改进EXXX/EpisodeXXX格式匹配
"""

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
import re
import os
import sys
import urllib.parse
from contextlib import closing
import json
import time

LOG_PREFIX = "[NextItemPlayer] "

class NextItemPlayer:
    def __init__(self):
        self.player = xbmc.Player()
        
    def get_current_filename(self):
        """获取当前播放文件名"""
        try:
            # 尝试通过JSON-RPC获取当前播放文件
            result = xbmc.executeJSONRPC('{"jsonrpc": "2.0", "method": "Player.GetItem", "params": {"playerid": 1, "properties": ["file"]}, "id": 1}')
            if '"file"' in result:
                import json
                data = json.loads(result)
                return data['result']['item'].get('file', '')
        except:
            pass
            
        try:
            # 尝试音频播放器ID
            result = xbmc.executeJSONRPC('{"jsonrpc": "2.0", "method": "Player.GetItem", "params": {"playerid": 0, "properties": ["file"]}, "id": 1}')
            if '"file"' in result:
                import json
                data = json.loads(result)
                return data['result']['item'].get('file', '')
        except:
            pass
            
        # 最后尝试使用InfoLabel
        try:
            filename = xbmc.getInfoLabel('Player.Filenameandpath')
            if filename and filename != "":
                return filename
        except:
            pass
            
        return ""

    def get_current_folder_path(self):
        """获取当前播放文件所在目录，支持局域网协议"""
        current_file = self.get_current_filename()
        if not current_file:
            return ""
        
        # 检测是否为网络路径协议
        network_protocols = ['smb://', 'nfs://', 'dav://', 'ftp://', 'ftps://', 'http://', 'https://', 'upnp://', 'plugin://']
        
        is_network_path = any(current_file.startswith(protocol) for protocol in network_protocols)
        
        if is_network_path:
            # 对于网络路径，使用urllib解析来获取目录部分
            parsed_url = urllib.parse.urlparse(current_file)
            path = parsed_url.path
            
            # 获取目录部分
            dir_path = os.path.dirname(path)
            
            # 重新构建URL
            folder_path = f"{parsed_url.scheme}://{parsed_url.netloc}{dir_path}"
            _masked_log(f'{LOG_PREFIX} Network path detected, folder: {folder_path}', xbmc.LOGDEBUG)
            return folder_path
        else:
            # 本地路径处理
            if os.path.isfile(current_file):
                return os.path.dirname(current_file)
        
        return ""

    def get_current_label(self):
        """获取当前播放项的标签"""
        try:
            label = xbmc.getInfoLabel('ListItem.Label')
            if label and label != "":
                return label
        except:
            pass
            
        # 如果ListItem.Label不可用，从文件路径中提取
        current_file = self.get_current_filename()
        if current_file:
            return os.path.basename(current_file)
        return ""

    def get_player_type(self):
        """获取当前播放类型"""
        try:
            result = xbmc.executeJSONRPC('{"jsonrpc": "2.0", "method": "Player.GetProperties", "params": {"playerid": 1, "properties": ["type"]}, "id": 1}')
            if '"type"' in result:
                import json
                data = json.loads(result)
                return data['result'].get('type', 'unknown')
        except:
            pass
            
        try:
            result = xbmc.executeJSONRPC('{"jsonrpc": "2.0", "method": "Player.GetProperties", "params": {"playerid": 0, "properties": ["type"]}, "id": 1}')
            if '"type"' in result:
                import json
                data = json.loads(result)
                return data['result'].get('type', 'unknown')
        except:
            pass
            
        return 'unknown'

    def play_media_by_episode_id(self, episode_id):
        """通过episode ID播放媒体"""
        # 先停止当前播放
        self.player_control('stop')
        # 等待一小段时间确保播放已停止
        time.sleep(0.5)
        
        # 构造JSON-RPC请求
        json_rpc_request = {
            "jsonrpc": "2.0",
            "method": "Player.Open",
            "params": {
                "item": {
                    "episodeid": episode_id
                }
            },
            "id": 1
        }
        
        result = xbmc.executeJSONRPC(str(json_rpc_request).replace("'", '"'))
        _masked_log(f'{LOG_PREFIX} JSON-RPC result: {result}', xbmc.LOGDEBUG)
        return result

    def get_database_path(self):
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

    @staticmethod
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

    @staticmethod
    def get_database_dir():
        """获取数据库目录（special://userdata/Database/），特殊环境回退 special://home/userdata/Database/"""
        try:
            db_dir = xbmcvfs.translatePath('special://userdata/Database/')
        except Exception:
            try:
                db_dir = xbmc.translatePath('special://userdata/Database/')
            except Exception:
                db_dir = ''
        if db_dir and os.path.isdir(db_dir):
            return db_dir
        try:
            home_dir = xbmcvfs.translatePath('special://home/userdata/Database/')
        except Exception:
            try:
                home_dir = xbmc.translatePath('special://home/userdata/Database/')
            except Exception:
                home_dir = ''
        if home_dir and os.path.isdir(home_dir):
            return home_dir
        return db_dir or home_dir or ''

    @staticmethod
    def get_no_core_db_path():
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

    def query_episode_by_dbid(self, dbid):
        """根据DBID查询episode信息"""
        db_path = self.get_database_path()
        
        if not os.path.exists(db_path):
            _masked_log(f'{LOG_PREFIX} Database not found: {db_path}', xbmc.LOGERROR)
            return None
            
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                cursor = conn.cursor()
                query = """
                SELECT idShow, idSeason, c13 
                FROM episode_view 
                WHERE idEpisode = ?
                """
                cursor.execute(query, (dbid,))
                result = cursor.fetchone()
                
                if result:
                    return {
                        'idShow': result[0],
                        'idSeason': result[1],
                        'episode_num': int(float(result[2]))
                    }
                else:
                    _masked_log(f'{LOG_PREFIX} Episode with DBID {dbid} not found in database', xbmc.LOGWARNING)
                    return None
                    
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} Error querying database: {str(e)}', xbmc.LOGERROR)
            return None

    def find_next_episode_by_db(self, current_info):
        """根据当前信息查找下一集"""
        db_path = self.get_database_path()
        
        if not os.path.exists(db_path):
            _masked_log(f'{LOG_PREFIX} Database not found: {db_path}', xbmc.LOGERROR)
            return None
            
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                cursor = conn.cursor()
                query = """
                SELECT idEpisode 
                FROM episode_view 
                WHERE idShow = ? AND idSeason = ? AND CAST(c13 AS INTEGER) = ?
                """
                cursor.execute(query, (current_info['idShow'], current_info['idSeason'], current_info['episode_num'] + 1))
                result = cursor.fetchone()
                
                if result:
                    return result[0]
                else:
                    _masked_log(f'{LOG_PREFIX} Next episode not found in database', xbmc.LOGDEBUG)
                    return None
                    
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} Error querying next episode: {str(e)}', xbmc.LOGERROR)
            return None

    def find_prev_episode_by_db(self, current_info):
        """根据当前信息查找上一集"""
        db_path = self.get_database_path()
        
        if not os.path.exists(db_path):
            _masked_log(f'{LOG_PREFIX} Database not found: {db_path}', xbmc.LOGERROR)
            return None
            
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                cursor = conn.cursor()
                query = """
                SELECT idEpisode 
                FROM episode_view 
                WHERE idShow = ? AND idSeason = ? AND CAST(c13 AS INTEGER) = ?
                """
                cursor.execute(query, (current_info['idShow'], current_info['idSeason'], current_info['episode_num'] - 1))
                result = cursor.fetchone()
                
                if result:
                    return result[0]
                else:
                    _masked_log(f'{LOG_PREFIX} Previous episode not found in database', xbmc.LOGDEBUG)
                    return None
                    
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} Error querying previous episode: {str(e)}', xbmc.LOGERROR)
            return None

    def play_media(self, filepath):
        """播放媒体文件"""
        if filepath:
            # 先停止当前播放
            self.player_control('stop')
            # 等待一小段时间确保播放已停止
            time.sleep(0.5)
            # 播放新文件
            xbmc.executebuiltin('PlayMedia("%s")' % filepath)
        else:
            _masked_log(f'{LOG_PREFIX} Cannot play media, file does not exist: {filepath}', xbmc.LOGWARNING)

    def player_control(self, command):
        """执行播放器控制命令"""
        xbmc.executebuiltin('PlayerControl(%s)' % command)

    def get_file_extension(self, filepath):
        """获取文件扩展名"""
        if isinstance(filepath, str):
            _, ext = os.path.splitext(filepath.lower())
            return ext
        return ""

    def is_media_file(self, filepath):
        """检查文件是否为媒体文件"""
        # 获取文件扩展名
        if isinstance(filepath, str):
            _, ext = os.path.splitext(filepath.lower())
            media_extensions = ['.mp4', '.mkv', '.avi', '.mov', '.wmv', '.flv', '.webm', '.m4v', '.mpg', '.mpeg', '.m2ts', '.ts', '.vob', '.iso', '.m3u8', '.mp3', '.flac', '.aac', '.wma', '.wav']
            return ext in media_extensions
        return False

    def extract_episode_number(self, filename):
        """提取E数字格式的集数 - 优先提取SXXEXX格式，其次是EXX格式"""
        if not filename:
            return None
            
        # 解码URL编码的字符（如果有的话）
        decoded_filename = urllib.parse.unquote(os.path.basename(filename))
        
        # 优先匹配 S01E05 这种格式
        se_pattern = r'[Ss](\d+)[Ee](\d+)'
        se_match = re.search(se_pattern, decoded_filename, re.IGNORECASE)
        if se_match:
            try:
                return int(se_match.group(2))  # 返回E后面的数字（集数）
            except ValueError:
                pass
        
        # 然后匹配 E05 或 Episode05 这种格式 - 修复正则表达式
        e_pattern = r'[Ee][Pp]?(\d{1,4})\b'
        e_match = re.search(e_pattern, decoded_filename, re.IGNORECASE)
        if e_match:
            try:
                return int(e_match.group(1))
            except ValueError:
                pass
                
        return None

    def extract_numbers_from_filename(self, filename):
        """从文件名中提取数字序列（排除年份、分辨率等）"""
        if not filename:
            return []
            
        # 解码URL编码的字符（如果有的话）
        decoded_filename = urllib.parse.unquote(os.path.basename(filename))

        
        # 去掉常见年份格式（四位数字，1900-2099）
        year_pattern = r'\b(19\d{2}|20\d{2})\b'
        # 去掉常见分辨率格式
        resolution_patterns = [
            r'\b(2160|1080|720)[Pp]?\b',
            r'\b4k\b',
            r'\b[0-9]{3,4}[Xx][0-9]{3,4}\b'
        ]
        # 去掉常见编码格式
        codec_patterns = [
            r'\b[Hh]26[45]\b',
            r'\b[Xx]26[45]\b',
            r'\b[AV]VC\d*\b',
            r'\bDTS\b',
            r'\bAAC\b',
            r'\bAC3\b',
            r'\bDDP?\d*\b'
        ]
        
        # 移除不需要的模式
        clean_name = re.sub(year_pattern, ' ', decoded_filename)
        for pattern in resolution_patterns:
            clean_name = re.sub(pattern, ' ', clean_name)
        for pattern in codec_patterns:
            clean_name = re.sub(pattern, ' ', clean_name)
        
        # 提取剩余的数字序列，但排除SXXEXX中的数字
        # 先移除SXXEXX格式
        clean_name = re.sub(r'[Ss]\d+[Ee]\d+', ' ', clean_name)
        
        # 提取剩余的数字序列
        numbers = []
        matches = re.findall(r'\b\d{1,4}\b', clean_name)  # 限制数字长度防止误匹配，使用单词边界
        for num_str in matches:
            try:
                num = int(num_str)
                # 排除太小的数字（可能是其他编号）以及明显的非集数
                if 0 < num < 1000:  # 一般集数不会超过1000
                    numbers.append(num)
            except ValueError:
                continue
        
        return sorted(list(set(numbers)))  # 去重并排序

    def find_next_episode_file(self, folder_path, current_episode, label, current_file_extension=None):
        """查找下一集文件 - 优先查找E数字格式，其次查找普通数字格式，优先选择相同扩展名的文件"""
        if not folder_path or current_episode is None:
            return None
            
        next_episode = current_episode + 1
        _masked_log(f'{LOG_PREFIX} Looking for next episode: {next_episode} in {folder_path}', xbmc.LOGDEBUG)
        
        # 获取目录列表
        files = self.list_directory(folder_path)
        
        # 首先查找相同扩展名的媒体文件
        same_ext_files = []
        other_media_files = []
        
        for file in files:
            if self.is_media_file(file):
                file_ext = self.get_file_extension(file)
                if current_file_extension and file_ext == current_file_extension:
                    same_ext_files.append(file)
                else:
                    other_media_files.append(file)
        
        # 优先在相同扩展名的文件中查找
        for file in same_ext_files:
            decoded_file = urllib.parse.unquote(file)
            
            # 检查SXXEXX格式 - 支持各种数字长度，如 S01E87, S01E087, S1E87 等
            se_pattern = r'[Ss]\d+[Ee]%d(?:\D|$)' % next_episode
            # 检查SXXEXX格式，也支持零填充版本（如 S01E087）
            se_zero_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(next_episode).zfill(2)
            # 检查SXXEXX格式，支持更多零填充情况
            se_more_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(next_episode).zfill(3)
            
            # 检查E数字格式（包括Episode形式）- 修复正则表达式以支持多种格式
            e_pattern = r'[Ee][Pp]?%d(?:\D|$)' % next_episode
            e_zero_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(next_episode).zfill(2)
            e_more_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(next_episode).zfill(3)
            # 中文“第N集”与 Episode N / EP N 格式
            cn_pattern = r'第\s*%d\s*集' % next_episode
            ep_word_pattern = r'(?i)\b(?:Episode|EP)\s*%s\b' % next_episode
            
            # 分别检查每个条件
            se_match = re.search(se_pattern, decoded_file, re.IGNORECASE)
            se_zero_match = re.search(se_zero_padded_pattern, decoded_file, re.IGNORECASE)
            se_more_match = re.search(se_more_padded_pattern, decoded_file, re.IGNORECASE)
            e_match = re.search(e_pattern, decoded_file, re.IGNORECASE)
            e_zero_match = re.search(e_zero_padded_pattern, decoded_file, re.IGNORECASE)
            e_more_match = re.search(e_more_padded_pattern, decoded_file, re.IGNORECASE)
            cn_match = re.search(cn_pattern, decoded_file)
            ep_word_match = re.search(ep_word_pattern, decoded_file)
            
            # 检查文件是否匹配任一模式
            if (se_match or se_zero_match or se_more_match or 
                e_match or e_zero_match or e_more_match or
                cn_match or ep_word_match):
                
                filepath = self.build_file_path(folder_path, file)
                
                # 检查文件是否存在
                if self.file_exists(filepath):
                    _masked_log(f'{LOG_PREFIX} Same extension file exists, returning: {filepath}', xbmc.LOGDEBUG)
                    return filepath
                else:
                    _masked_log(f'{LOG_PREFIX} Same extension file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        # 如果相同扩展名中没找到，在其他媒体文件中查找
        for file in other_media_files:
            decoded_file = urllib.parse.unquote(file)
            
            # 检查SXXEXX格式
            se_pattern = r'[Ss]\d+[Ee]%d(?:\D|$)' % next_episode
            se_zero_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(next_episode).zfill(2)
            se_more_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(next_episode).zfill(3)
            
            # 检查E数字格式
            e_pattern = r'[Ee][Pp]?%d(?:\D|$)' % next_episode
            e_zero_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(next_episode).zfill(2)
            e_more_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(next_episode).zfill(3)
            # 中文“第N集”与 Episode N / EP N 格式
            cn_pattern = r'第\s*%d\s*集' % next_episode
            ep_word_pattern = r'(?i)\b(?:Episode|EP)\s*%s\b' % next_episode
            
            # 分别检查每个条件
            se_match = re.search(se_pattern, decoded_file, re.IGNORECASE)
            se_zero_match = re.search(se_zero_padded_pattern, decoded_file, re.IGNORECASE)
            se_more_match = re.search(se_more_padded_pattern, decoded_file, re.IGNORECASE)
            e_match = re.search(e_pattern, decoded_file, re.IGNORECASE)
            e_zero_match = re.search(e_zero_padded_pattern, decoded_file, re.IGNORECASE)
            e_more_match = re.search(e_more_padded_pattern, decoded_file, re.IGNORECASE)
            cn_match = re.search(cn_pattern, decoded_file)
            ep_word_match = re.search(ep_word_pattern, decoded_file)
            
            # 检查文件是否匹配任一模式
            if (se_match or se_zero_match or se_more_match or 
                e_match or e_zero_match or e_more_match or
                cn_match or ep_word_match):
                
                filepath = self.build_file_path(folder_path, file)
                
                if self.file_exists(filepath):
                    _masked_log(f'{LOG_PREFIX} Other extension media file exists, returning: {filepath}', xbmc.LOGDEBUG)
                    return filepath
                else:
                    _masked_log(f'{LOG_PREFIX} Other extension media file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        # 如果没找到E数字格式，再查找普通数字序列（仍优先考虑相同扩展名）
        current_numbers = self.extract_numbers_from_filename(label)
        for current_num in reversed(current_numbers):  # 从最大的数字开始尝试
            next_num = current_num + 1
            
            # 先检查相同扩展名的文件
            for file in same_ext_files:
                decoded_file = urllib.parse.unquote(file)
                # 使用单词边界确保精确匹配
                number_match = re.search(r'\b%d\b' % next_num, decoded_file)
                
                if number_match:
                    filepath = self.build_file_path(folder_path, file)
                    
                    if self.file_exists(filepath):
                        _masked_log(f'{LOG_PREFIX} Same extension number-based match found: {filepath}', xbmc.LOGDEBUG)
                        return filepath
                    else:
                        _masked_log(f'{LOG_PREFIX} Same extension file does not exist: {filepath}', xbmc.LOGDEBUG)
            
            # 再检查其他媒体文件
            for file in other_media_files:
                decoded_file = urllib.parse.unquote(file)
                # 使用单词边界确保精确匹配
                number_match = re.search(r'\b%d\b' % next_num, decoded_file)
                
                if number_match:
                    filepath = self.build_file_path(folder_path, file)
                    
                    if self.file_exists(filepath):
                        _masked_log(f'{LOG_PREFIX} Other extension number-based match found: {filepath}', xbmc.LOGDEBUG)
                        return filepath
                    else:
                        _masked_log(f'{LOG_PREFIX} Other extension file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        _masked_log(f'{LOG_PREFIX} Could not find next episode after {current_episode}', xbmc.LOGDEBUG)
        return None

    def find_previous_episode_file(self, folder_path, current_episode, label, current_file_extension=None):
        """查找上一集文件 - 优先查找E数字格式，其次查找普通数字格式，优先选择相同扩展名的文件"""
        if not folder_path or current_episode is None or current_episode <= 1:
            return None
            
        prev_episode = current_episode - 1
        _masked_log(f'{LOG_PREFIX} Looking for previous episode: {prev_episode} in {folder_path}', xbmc.LOGDEBUG)
        
        # 获取目录列表
        files = self.list_directory(folder_path)
        
        # 首先查找相同扩展名的媒体文件
        same_ext_files = []
        other_media_files = []
        
        for file in files:
            if self.is_media_file(file):
                file_ext = self.get_file_extension(file)
                if current_file_extension and file_ext == current_file_extension:
                    same_ext_files.append(file)
                else:
                    other_media_files.append(file)
        
        # 优先在相同扩展名的文件中查找
        for file in same_ext_files:
            decoded_file = urllib.parse.unquote(file)
            
            # 检查SXXEXX格式 - 支持各种数字长度，如 S01E86, S01E086, S1E86 等
            se_pattern = r'[Ss]\d+[Ee]%d(?:\D|$)' % prev_episode
            # 检查SXXEXX格式，也支持零填充版本（如 S01E086）
            se_zero_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(prev_episode).zfill(2)
            # 检查SXXEXX格式，支持更多零填充情况
            se_more_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(prev_episode).zfill(3)
            
            # 检查E数字格式（包括Episode形式）- 修复正则表达式
            e_pattern = r'[Ee][Pp]?%d(?:\D|$)' % prev_episode
            e_zero_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(prev_episode).zfill(2)
            e_more_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(prev_episode).zfill(3)
            
            # 分别检查每个条件
            se_match = re.search(se_pattern, decoded_file, re.IGNORECASE)
            se_zero_match = re.search(se_zero_padded_pattern, decoded_file, re.IGNORECASE)
            se_more_match = re.search(se_more_padded_pattern, decoded_file, re.IGNORECASE)
            e_match = re.search(e_pattern, decoded_file, re.IGNORECASE)
            e_zero_match = re.search(e_zero_padded_pattern, decoded_file, re.IGNORECASE)
            e_more_match = re.search(e_more_padded_pattern, decoded_file, re.IGNORECASE)
            
            # 检查文件是否匹配任一模式
            if (se_match or se_zero_match or se_more_match or 
                e_match or e_zero_match or e_more_match):
                
                filepath = self.build_file_path(folder_path, file)
                
                if self.file_exists(filepath):
                    _masked_log(f'{LOG_PREFIX} Same extension file exists, returning: {filepath}', xbmc.LOGDEBUG)
                    return filepath
                else:
                    _masked_log(f'{LOG_PREFIX} Same extension file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        # 如果相同扩展名中没找到，在其他媒体文件中查找
        for file in other_media_files:
            decoded_file = urllib.parse.unquote(file)
            
            # 检查SXXEXX格式
            se_pattern = r'[Ss]\d+[Ee]%d(?:\D|$)' % prev_episode
            se_zero_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(prev_episode).zfill(2)
            se_more_padded_pattern = r'[Ss]\d+[Ee]%s(?:\D|$)' % str(prev_episode).zfill(3)
            
            # 检查E数字格式
            e_pattern = r'[Ee][Pp]?%d(?:\D|$)' % prev_episode
            e_zero_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(prev_episode).zfill(2)
            e_more_padded_pattern = r'[Ee][Pp]?%s(?:\D|$)' % str(prev_episode).zfill(3)
            
            # 分别检查每个条件
            se_match = re.search(se_pattern, decoded_file, re.IGNORECASE)
            se_zero_match = re.search(se_zero_padded_pattern, decoded_file, re.IGNORECASE)
            se_more_match = re.search(se_more_padded_pattern, decoded_file, re.IGNORECASE)
            e_match = re.search(e_pattern, decoded_file, re.IGNORECASE)
            e_zero_match = re.search(e_zero_padded_pattern, decoded_file, re.IGNORECASE)
            e_more_match = re.search(e_more_padded_pattern, decoded_file, re.IGNORECASE)
            
            # 检查文件是否匹配任一模式
            if (se_match or se_zero_match or se_more_match or 
                e_match or e_zero_match or e_more_match):
                
                filepath = self.build_file_path(folder_path, file)
                
                if self.file_exists(filepath):
                    _masked_log(f'{LOG_PREFIX} Other extension media file exists, returning: {filepath}', xbmc.LOGDEBUG)
                    return filepath
                else:
                    _masked_log(f'{LOG_PREFIX} Other extension media file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        # 如果没找到E数字格式，再查找普通数字序列（仍优先考虑相同扩展名）
        current_numbers = self.extract_numbers_from_filename(label)
        for current_num in reversed(current_numbers):  # 从最大的数字开始尝试
            if current_num <= 1:
                continue
            prev_num = current_num - 1
            
            # 先检查相同扩展名的文件
            for file in same_ext_files:
                decoded_file = urllib.parse.unquote(file)
                # 使用单词边界确保精确匹配
                number_match = re.search(r'\b%d\b' % prev_num, decoded_file)
                
                if number_match:
                    filepath = self.build_file_path(folder_path, file)
                    
                    if self.file_exists(filepath):
                        _masked_log(f'{LOG_PREFIX} Same extension previous number-based match found: {filepath}', xbmc.LOGDEBUG)
                        return filepath
                    else:
                        _masked_log(f'{LOG_PREFIX} Same extension file does not exist: {filepath}', xbmc.LOGDEBUG)
            
            # 再检查其他媒体文件
            for file in other_media_files:
                decoded_file = urllib.parse.unquote(file)
                # 使用单词边界确保精确匹配
                number_match = re.search(r'\b%d\b' % prev_num, decoded_file)
                
                if number_match:
                    filepath = self.build_file_path(folder_path, file)
                    
                    if self.file_exists(filepath):
                        _masked_log(f'{LOG_PREFIX} Other extension previous number-based match found: {filepath}', xbmc.LOGDEBUG)
                        return filepath
                    else:
                        _masked_log(f'{LOG_PREFIX} Other extension file does not exist: {filepath}', xbmc.LOGDEBUG)
        
        _masked_log(f'{LOG_PREFIX} Could not find previous episode before {current_episode}', xbmc.LOGDEBUG)
        return None

    def file_exists(self, filepath):
        """检查文件是否存在，支持局域网协议"""
        network_protocols = ['smb://', 'nfs://', 'dav://', 'ftp://', 'ftps://', 'http://', 'https://', 'upnp://', 'plugin://']
        
        is_network_path = any(filepath.startswith(protocol) for protocol in network_protocols)
        
        if is_network_path:
            # 对于网络路径，使用xbmcvfs检查
            try:
                return xbmcvfs.exists(filepath)
            except:
                return False
        else:
            # 本地路径处理
            return os.path.isfile(filepath)

    def build_file_path(self, folder_path, filename):
        """构建文件路径，处理不同协议"""
        network_protocols = ['smb://', 'nfs://', 'dav://', 'ftp://', 'ftps://', 'http://', 'https://', 'upnp://', 'plugin://']
        
        is_network_path = any(folder_path.startswith(protocol) for protocol in network_protocols)
        
        if is_network_path:
            # 对于网络路径，使用URL拼接方式
            if folder_path.endswith('/'):
                return folder_path + filename
            else:
                return folder_path + '/' + filename
        else:
            # 本地路径处理
            return os.path.join(folder_path, filename)

    def list_directory(self, path):
        """列出目录中的文件，支持局域网协议"""
        if not path:
            return []
            
        files = []
        try:
            # 尝试使用xbmcvfs
            dirs, files_list = xbmcvfs.listdir(path)
            files.extend(files_list)
            files.extend(dirs)
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} xbmcvfs.listdir failed: {str(e)}', xbmc.LOGDEBUG)
            # 如果xbmcvfs失败，使用os模块（仅限本地路径）
            try:
                if not any(path.startswith(protocol) for protocol in ['smb://', 'nfs://', 'dav://', 'ftp://', 'ftps://', 'http://', 'https://', 'upnp://', 'plugin://']):
                    files = os.listdir(path)
                else:
                    # 对于网络路径，返回空列表，因为os无法处理这些路径
                    _masked_log(f'{LOG_PREFIX} Cannot list network directory with os module: {path}', xbmc.LOGDEBUG)
                    return []
            except Exception as e2:
                _masked_log(f'{LOG_PREFIX} Cannot list directory: {path} - Error: {str(e2)}', xbmc.LOGERROR)
                return []
        
        return files

    def is_dir(self, path):
        """检查路径是否为目录"""
        try:
            # 尝试使用xbmcvfs
            return xbmcvfs.exists(path) and xbmcvfs.isdir(path)
        except:
            # 对于网络路径，无法可靠判断是否为目录，返回False
            network_protocols = ['smb://', 'nfs://', 'dav://', 'ftp://', 'ftps://', 'http://', 'https://', 'upnp://', 'plugin://']
            if any(path.startswith(protocol) for protocol in network_protocols):
                return False
            # 对于本地路径，使用os模块
            return os.path.isdir(path)

    def format_seconds(self, seconds):
        """将秒数格式化为 HH:MM:SS 或 MM:SS 字符串。"""
        hours = seconds // 3600
        minutes = (seconds % 3600) // 60
        secs = seconds % 60
        if hours > 0:
            return f"{hours:02d}:{minutes:02d}:{secs:02d}"
        else:
            return f"{minutes:02d}:{secs:02d}"

    def parse_time_string(self, time_str):
        """将 "HH:MM:SS" 或 "MM:SS" 格式的字符串解析为总秒数。"""
        if not time_str:
            return 0
        match = re.match(r'^(?:(\d+):)?(\d+):(\d+)$', time_str)
        if not match:
            _masked_log(f'{LOG_PREFIX} 时间格式无效: \'{time_str}\'', xbmc.LOGERROR)
            return 0
        hours, minutes, seconds = match.groups()
        hours = int(hours) if hours else 0
        return hours * 3600 + int(minutes) * 60 + int(seconds)

    def get_next_episode_info(self, id_show, id_season, current_episode_number):
        """从数据库获取下一集的信息。"""
        db_path = self.get_database_path()
        if not xbmcvfs.exists(db_path):
            _masked_log(f'{LOG_PREFIX} 数据库文件不存在: {db_path}', xbmc.LOGERROR)
            return None

        try:
            conn = sqlite3.connect(db_path)
            cursor = conn.cursor()
            
            # 查询下一集的idEpisode
            query = """
            SELECT idEpisode
            FROM episode_view
            WHERE idShow = ? AND idSeason = ? AND CAST(c13 AS INTEGER) = ?
            """
            next_episode_number = current_episode_number + 1
            cursor.execute(query, (id_show, id_season, next_episode_number))
            result = cursor.fetchone()
            
            conn.close()
            
            if result:
                return result[0]
            else:
                _masked_log(f'{LOG_PREFIX} 未找到下一集: idShow={id_show}, idSeason={id_season}, EpisodeNumber={next_episode_number}')
                return None
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} 查询数据库失败: {e}', xbmc.LOGERROR)
            return None

    def play_next_episode_db(self, dbid, id_show, id_season, current_episode_number):
        """使用数据库信息播放下一集。"""
        # 获取下一集信息
        next_dbid = self.get_next_episode_info(id_show, id_season, current_episode_number)
        
        if next_dbid is None:
            _masked_log(f'{LOG_PREFIX} 未找到下一集，可能是季末或剧终。')
            xbmcgui.Dialog().notification("提示", "当前剧集已全部播放完毕", xbmcgui.NOTIFICATION_INFO, 5000)
            return False
        
        # 先停止当前播放
        self.player_control('stop')
        # 等待一小段时间确保播放已停止
        time.sleep(0.5)
        
        # 使用JSON-RPC播放下一集
        try:
            params = {
                "item": {
                    "episodeid": next_dbid
                }
            }
            result = xbmc.executeJSONRPC(json.dumps({
                "jsonrpc": "2.0",
                "method": "Player.Open",
                "params": params,
                "id": 1
            }))
            
            response = json.loads(result)
            if "error" in response:
                _masked_log(f'{LOG_PREFIX} 播放下一集失败: {response["error"]["message"]}', xbmc.LOGERROR)
                return False
            else:
                _masked_log(f'{LOG_PREFIX} 成功播放下一集 (DBID: {next_dbid})')
                return True
        except Exception as e:
            _masked_log(f'{LOG_PREFIX} 调用JSON-RPC播放下一集时出错: {e}', xbmc.LOGERROR)
            return False

    def run_next(self):
        """执行下一集操作"""
        # 检查当前内容类型
        is_episodes_content = xbmc.getCondVisibility('VideoPlayer.Content(Episodes)')
        _masked_log(f'{LOG_PREFIX} VideoPlayer.Content(Episodes) condition: {is_episodes_content}', xbmc.LOGDEBUG)
        
        if is_episodes_content:
            # 情况1：如果是剧集内容，使用数据库查询
            dbid = xbmc.getInfoLabel('VideoPlayer.DBID')
            if not dbid or dbid == '':
                _masked_log(f'{LOG_PREFIX} No DBID found, falling back to file system method', xbmc.LOGDEBUG)
                self.run_next_filesystem()
                return
                
            try:
                dbid = int(dbid)
            except ValueError:
                _masked_log(f'{LOG_PREFIX} Invalid DBID format: {dbid}', xbmc.LOGERROR)
                self.run_next_filesystem()
                return
                
            # 查询当前剧集信息
            current_info = self.query_episode_by_dbid(dbid)
            if not current_info:
                _masked_log(f'{LOG_PREFIX} Could not find episode info for DBID {dbid}, falling back to file system method', xbmc.LOGDEBUG)
                self.run_next_filesystem()
                return
                
            # 查找下一集
            next_episode_id = self.find_next_episode_by_db(current_info)
            if next_episode_id:
                # 播放下一集（已在play_media_by_episode_id中先停止再播放）
                result = self.play_media_by_episode_id(next_episode_id)
                _masked_log(f'{LOG_PREFIX} Played next episode with ID {next_episode_id}, result: {result}', xbmc.LOGDEBUG)
                # 立即退出，防止影响其他脚本
                sys.exit(0)
            else:
                # 没有下一集，显示通知
                xbmcgui.Dialog().notification(
                    "提示",
                    "当前剧集已全部播放完毕",
                    xbmcgui.NOTIFICATION_INFO,
                    3000
                )
                _masked_log(f'{LOG_PREFIX} No next episode found in database', xbmc.LOGDEBUG)
                # 即使没有找到下一集也要退出，避免后续执行
                sys.exit(0)
        else:
            # 情况2：如果不是剧集内容，使用文件系统方法
            self.run_next_filesystem()

    def run_next_filesystem(self):
        """执行下一集操作（文件系统方法）"""
        player_type = self.get_player_type()
        
        if player_type == 'audio':
            _masked_log(f'{LOG_PREFIX} Audio playing, using default next', xbmc.LOGDEBUG)
            self.player_control('next')
            # 音频播放也需要立即退出
            sys.exit(0)
            return

        if player_type != 'video':
            # 不是视频也不是音频，直接返回
            _masked_log(f'{LOG_PREFIX} Unknown player type: {player_type}, using default next', xbmc.LOGDEBUG)
            self.player_control('next')
            # 即使未知类型也要退出
            sys.exit(0)
            return

        current_file = self.get_current_filename()
        current_label = self.get_current_label()
        current_file_extension = self.get_file_extension(current_file)
        
        _masked_log(f'{LOG_PREFIX} Current file: {current_file}', xbmc.LOGDEBUG)
        _masked_log(f'{LOG_PREFIX} Current label: {current_label}', xbmc.LOGDEBUG)
        _masked_log(f'{LOG_PREFIX} Current file extension: {current_file_extension}', xbmc.LOGDEBUG)
        
        # 检查是否包含E数字格式
        episode_num = self.extract_episode_number(current_file)
        if episode_num is not None:
            _masked_log(f'{LOG_PREFIX} Found episode number: {episode_num}', xbmc.LOGDEBUG)
            # 包含E数字格式，停止当前播放并查找下一集
            folder_path = self.get_current_folder_path()
            if folder_path:
                next_file = self.find_next_episode_file(folder_path, episode_num, current_label, current_file_extension)
                
                if next_file:
                    # 播放下一集（已在play_media中先停止再播放）
                    self.play_media(next_file)
                    _masked_log(f'{LOG_PREFIX} Successfully played next episode: {next_file}', xbmc.LOGDEBUG)
                    # 播放成功后立即退出
                    sys.exit(0)
                else:
                    # 如果没找到下一集，继续使用默认行为
                    _masked_log(f'{LOG_PREFIX} Could not find next episode, using default next', xbmc.LOGDEBUG)
                    self.player_control('next')
                    # 执行完后立即退出
                    sys.exit(0)
            else:
                _masked_log(f'{LOG_PREFIX} Could not determine folder path, using default next', xbmc.LOGDEBUG)
                self.player_control('next')
                # 执行完后立即退出
                sys.exit(0)
        else:
            # 不包含E数字格式，直接执行默认行为
            _masked_log(f'{LOG_PREFIX} No episode number found, using default next', xbmc.LOGDEBUG)
            self.player_control('next')
            # 执行完后立即退出
            sys.exit(0)

    def is_episode_playing(self):
        """判断当前是否播放剧集（含已刮削和未刮削），返回 (是否剧集, 判定依据)。

        注意：只识别明确的剧集特征，不能把电影名里的普通数字（如 The.Equalizer.3）
        当成集数，否则会把电影误判成剧集。
        """
        # 1. Kodi 已刮削的剧集
        if xbmc.getCondVisibility('VideoPlayer.Content(Episodes)'):
            return True, 'VideoPlayer.Content(Episodes)'

        current_file = self.get_current_filename() or ''
        folder_path = self.get_current_folder_path() or ''
        title = ''
        try:
            title = xbmc.getInfoLabel('Player.Title') or ''
        except Exception:
            pass

        decoded_file = urllib.parse.unquote(current_file)
        name = os.path.basename(decoded_file)

        # 2. 明确的剧集文件名特征
        if re.search(r'[Ss]\d{1,2}[Ee]\d{1,4}(?:\D|$)', name):
            return True, 'filename SxxExx'
        if re.search(r'(?:^|[^A-Za-z0-9])[Ee][Pp]?\d{1,4}(?:\D|$)', name):
            return True, 'filename Exx'
        if re.search(r'(?i)\bEpisode\s*\d{1,4}\b', name) or re.search(r'(?i)\bEP\s*\d{1,4}\b', name):
            return True, 'filename Episode N'
        if re.search(r'第\s*\d{1,4}\s*集', name):
            return True, 'filename 第N集'

        # 3. 标题中的季集标记（部分未刮削源标题会带）
        if re.search(r'[Ss]\d{1,2}[Ee]\d{1,4}(?:\D|$)', title) or re.search(r'第\s*\d{1,4}\s*集', title):
            return True, 'title episode tag'

        # 4. 标准剧集目录结构 .../Season 01/... 或 .../S01/...
        path_text = urllib.parse.unquote(current_file + ' ' + folder_path)
        if re.search(r'[\\/](?:Season\s*\d{1,2}|S\d{1,2})(?:[\\/]|$)', path_text, re.IGNORECASE):
            return True, 'season folder'

        # 5. 目录名以 “N集” 结尾
        last_dir = os.path.basename(os.path.normpath(folder_path)) if folder_path else ''
        if re.search(r'\d{1,4}\s*集\s*$', last_dir):
            return True, 'folder N集'

        return False, 'not episode'

    def play_next_episode_from_filesystem(self):
        """只按文件名/目录查找并播放下一集，绝不执行 PlayerControl(next)。"""
        current_file = self.get_current_filename()
        folder_path = self.get_current_folder_path()
        if not current_file or not folder_path:
            _masked_log(f'{LOG_PREFIX} 无法获取当前文件或目录，跳过文件查找', xbmc.LOGDEBUG)
            return False

        decoded_file = urllib.parse.unquote(current_file)
        name = os.path.basename(decoded_file)
        episode_num = self.extract_episode_number(decoded_file)

        # 中文 “第N集” 命名
        if episode_num is None:
            m = re.search(r'第\s*(\d{1,4})\s*集', name)
            if m:
                episode_num = int(m.group(1))

        # Episode N / EP N 命名
        if episode_num is None:
            m = re.search(r'(?i)\bEpisode\s*(\d{1,4})\b', name) or re.search(r'(?i)\bEP\s*(\d{1,4})\b', name)
            if m:
                episode_num = int(m.group(1))

        if episode_num is None:
            _masked_log(f'{LOG_PREFIX} 文件名不含可识别集数，未找到下一集', xbmc.LOGDEBUG)
            return False

        current_label = self.get_current_label()
        ext = self.get_file_extension(decoded_file)
        next_file = self.find_next_episode_file(folder_path, episode_num, current_label, ext)
        if not next_file:
            _masked_log(f'{LOG_PREFIX} 目录中未找到下一集文件', xbmc.LOGDEBUG)
            return False

        _masked_log(f'{LOG_PREFIX} 文件系统找到下一集: {next_file}', xbmc.LOGDEBUG)
        self.play_media(next_file)
        return True

    def play_next_episode_silent(self):
        """兼容旧调用：仅做文件系统下一集查找，不再先执行 PlayerControl(next)。"""
        return self.play_next_episode_from_filesystem()

    def run_next_with_end_logic(self):
        """执行下一项：剧集跳下一集；非剧集只执行一次下一章节。"""
        _masked_log(f'{LOG_PREFIX} 运行带有end逻辑的下一集功能', xbmc.LOGDEBUG)

        is_episode, reason = self.is_episode_playing()
        _masked_log(f'{LOG_PREFIX} 剧集判定: {is_episode}, 依据: {reason}', xbmc.LOGDEBUG)

        if not is_episode:
            # 电影等非剧集内容：PlayerControl(next) 即下一章节，只执行一次
            _masked_log(f'{LOG_PREFIX} 非剧集内容，执行下一章节', xbmc.LOGDEBUG)
            self.player_control('next')
            sys.exit(0)

        # 剧集：已刮削时优先用数据库
        if xbmc.getCondVisibility('VideoPlayer.Content(Episodes)'):
            current_dbid_str = xbmc.getInfoLabel('VideoPlayer.DBID')
            current_dbid = int(current_dbid_str) if current_dbid_str and current_dbid_str.isdigit() else None

            if current_dbid:
                current_info = self.query_episode_by_dbid(current_dbid)
                if current_info:
                    success = self.play_next_episode_db(
                        current_dbid,
                        current_info['idShow'],
                        current_info['idSeason'],
                        current_info['episode_num'],
                    )
                    if success:
                        sys.exit(0)
                    _masked_log(f'{LOG_PREFIX} 数据库方式播放下一集失败，回退文件系统', xbmc.LOGDEBUG)

        # 未刮削剧集，或数据库方式失败：文件系统查找下一集
        success = self.play_next_episode_from_filesystem()
        if not success:
            _masked_log(f'{LOG_PREFIX} 未找到下一集', xbmc.LOGDEBUG)
            xbmcgui.Dialog().notification(
                '提示',
                '未找到下一集',
                xbmcgui.NOTIFICATION_INFO,
                3000,
            )
        sys.exit(0)

    def run_previous(self):
        """执行上一集操作"""
        # 检查当前内容类型
        is_episodes_content = xbmc.getCondVisibility('VideoPlayer.Content(Episodes)')
        _masked_log(f'{LOG_PREFIX} VideoPlayer.Content(Episodes) condition: {is_episodes_content}', xbmc.LOGDEBUG)
        
        if is_episodes_content:
            # 情况1：如果是剧集内容，使用数据库查询
            dbid = xbmc.getInfoLabel('VideoPlayer.DBID')
            if not dbid or dbid == '':
                _masked_log(f'{LOG_PREFIX} No DBID found, falling back to file system method', xbmc.LOGDEBUG)
                self.run_previous_filesystem()
                return
                
            try:
                dbid = int(dbid)
            except ValueError:
                _masked_log(f'{LOG_PREFIX} Invalid DBID format: {dbid}', xbmc.LOGERROR)
                self.run_previous_filesystem()
                return
                
            # 查询当前剧集信息
            current_info = self.query_episode_by_dbid(dbid)
            if not current_info:
                _masked_log(f'{LOG_PREFIX} Could not find episode info for DBID {dbid}, falling back to file system method', xbmc.LOGDEBUG)
                self.run_previous_filesystem()
                return
                
            # 查找上一集
            prev_episode_id = self.find_prev_episode_by_db(current_info)
            if prev_episode_id:
                # 播放上一集（已在play_media_by_episode_id中先停止再播放）
                result = self.play_media_by_episode_id(prev_episode_id)
                _masked_log(f'{LOG_PREFIX} Played previous episode with ID {prev_episode_id}, result: {result}', xbmc.LOGDEBUG)
                # 立即退出，防止影响其他脚本
                sys.exit(0)
            else:
                # 没有上一集，显示通知
                xbmcgui.Dialog().notification(
                    "提示",
                    "未找到上一集",
                    xbmcgui.NOTIFICATION_INFO,
                    3000
                )
                _masked_log(f'{LOG_PREFIX} No previous episode found in database', xbmc.LOGDEBUG)
                # 即使没有找到上一集也要退出
                sys.exit(0)
        else:
            # 情况2：如果不是剧集内容，使用文件系统方法
            self.run_previous_filesystem()

    def run_previous_filesystem(self):
        """执行上一集操作（文件系统方法）"""
        player_type = self.get_player_type()
        
        if player_type == 'audio':
            _masked_log(f'{LOG_PREFIX} Audio playing, using default previous', xbmc.LOGDEBUG)
            self.player_control('previous')
            # 音频播放也需要立即退出
            sys.exit(0)
            return

        if player_type != 'video':
            # 不是视频也不是音频，直接返回
            _masked_log(f'{LOG_PREFIX} Unknown player type: {player_type}, using default previous', xbmc.LOGDEBUG)
            self.player_control('previous')
            # 即使未知类型也要退出
            sys.exit(0)
            return

        current_file = self.get_current_filename()
        current_label = self.get_current_label()
        current_file_extension = self.get_file_extension(current_file)
        
        _masked_log(f'{LOG_PREFIX} Current file: {current_file}', xbmc.LOGDEBUG)
        _masked_log(f'{LOG_PREFIX} Current label: {current_label}', xbmc.LOGDEBUG)
        _masked_log(f'{LOG_PREFIX} Current file extension: {current_file_extension}', xbmc.LOGDEBUG)
        
        # 检查是否包含E数字格式
        episode_num = self.extract_episode_number(current_file)
        if episode_num is not None and episode_num > 1:
            _masked_log(f'{LOG_PREFIX} Found episode number: {episode_num}', xbmc.LOGDEBUG)
            # 包含E数字格式，停止当前播放并查找上一集
            folder_path = self.get_current_folder_path()
            if folder_path:
                prev_file = self.find_previous_episode_file(folder_path, episode_num, current_label, current_file_extension)
                
                if prev_file:
                    # 播放上一集（已在play_media中先停止再播放）
                    self.play_media(prev_file)
                    _masked_log(f'{LOG_PREFIX} Successfully played previous episode: {prev_file}', xbmc.LOGDEBUG)
                    # 播放成功后立即退出
                    sys.exit(0)
                else:
                    # 如果没找到上一集，继续使用默认行为
                    _masked_log(f'{LOG_PREFIX} Could not find previous episode, using default previous', xbmc.LOGDEBUG)
                    self.player_control('previous')
                    # 执行完后立即退出
                    sys.exit(0)
            else:
                _masked_log(f'{LOG_PREFIX} Could not determine folder path, using default previous', xbmc.LOGDEBUG)
                self.player_control('previous')
                # 执行完后立即退出
                sys.exit(0)
        else:
            # 不包含E数字格式或已是第一集，直接执行默认行为
            _masked_log(f'{LOG_PREFIX} No episode number found or first episode, using default previous', xbmc.LOGDEBUG)
            self.player_control('previous')
            # 执行完后立即退出
            sys.exit(0)

def main():
    if len(sys.argv) < 2:
        _masked_log(f'{LOG_PREFIX} No argument provided', xbmc.LOGERROR)
        # 即使参数不足也退出
        sys.exit(1)
        return

    action = sys.argv[1].lower()
    _masked_log(f'{LOG_PREFIX} Running with action: {action}', xbmc.LOGDEBUG)

    player = NextItemPlayer()
    
    if action == 'next':
        player.run_next_with_end_logic()  # 使用tvjump的end逻辑
    elif action == 'previous':
        player.run_previous()
    else:
        _masked_log(f'{LOG_PREFIX} Invalid argument: {action}', xbmc.LOGERROR)
        # 即使参数无效也退出
        sys.exit(1)

if __name__ == '__main__':
    main()