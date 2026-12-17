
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
import re
import os
import time
import threading
import sys
import json
from tempfile import gettempdir
from urllib.parse import urlparse, parse_qs, unquote_plus, unquote

SCRIPT_NAME = "ISO_Resume_Point_Extractor"
SCRIPT_PATH = "special://skin/scripts/resumeplay.py"
COMMON_VIDEO_FORMATS = {"MKV", "MP4", "TS", "M2TS", "AVI", "FLV", "WMV", "MOV", "MPG", "MPEG", "VOB"}
WINDOW_HOME_ID = 10000
WINDOW_HOME_FILE = "Home.xml"
RESUME_TEMP_FILE = os.path.join(gettempdir(), "resume.txt")
FULLSCREEN_TIMEOUT_TICKS = 400  # 400 * 0.1s = 40s
SELECT_DIALOG_ID = 12000
SELECT_DIALOG_XML = "DialogSelect.xml"
# plugin:// 列表项的 ListItem.Filename 通常为空，匹配必须走 FilenameAndPath
PLUGIN_SCHEMES = ("plugin://", "plugin3://", "upnp://", "strm://")
# 参与身份标识提取的强特征参数，按区分度从高到低排列
STRONG_ID_PARAMS = (
    "file_id", "link_id", "play_id", "id", "imdb", "tmdb",
    "vid", "vod_id", "season", "episode", "file_path",
)
MIN_TOKEN_LEN = 4  # 短于此长度的键/标识一律丢弃，避免退化成全表匹配

class ISOResumeExtractor:
    def __init__(self):
        self.args = sys.argv[1:] if len(sys.argv) > 1 else []
        self.is_folder_play = "folderplay" in self.args
        
        # 初始化 monitor
        self.monitor = xbmc.Monitor()
        
        self.info_delay = self._get_info_delay_param()
        
        self.current_filename = xbmc.getInfoLabel("ListItem.Filename").strip()
        self.current_file_path = self._get_file_path()
        self.in_video_info = self._check_video_info_window()
        self.is_iso = self._check_iso_file()
        self.is_resumable = self._check_resumable()
        self.video_db_path = self._find_latest_video_db()
        self.resume_time = None  # 初始续播点
        self.resume_source = ""  # 续播点来源标记：JSON-RPC / 数据库 bookmark / PercentPlayed 估算
        self.runtime_seconds = None  # 影片总时长（秒），由 JSON-RPC 一并取回，供百分比兜底使用
        self.resume_time_hhmmss = ""
        self.theoretical_time = self._calc_theoretical_resume_time()
        self.theoretical_time_failed = self.theoretical_time is None
        self.seek_executed = False  # 标记seek是否已执行
        
        # 初始化临时文件
        self._init_resume_temp_file()

    def log(self, message):
        _masked_log(sanitize_credentials(f"[{SCRIPT_NAME}] {message}"), level=xbmc.LOGINFO)

    # 初始化续播点临时文件
    def _init_resume_temp_file(self):
        try:
            if not os.path.exists(RESUME_TEMP_FILE):
                with open(RESUME_TEMP_FILE, 'w') as f:
                    f.write("0")
                self.log(f"创建临时文件: {RESUME_TEMP_FILE}")
            else:
                self.log(f"临时文件已存在: {RESUME_TEMP_FILE}")
        except Exception as e:
            self.log(f"初始化临时文件失败: {str(e)}")

    # 写入续播点到临时文件
    def _write_resume_to_temp(self, value):
        try:
            with open(RESUME_TEMP_FILE, 'w') as f:
                f.write(str(value))
            self.log(f"临时文件更新续播点: {value} 秒")
        except Exception as e:
            self.log(f"写入临时文件失败: {str(e)}")

    # 从临时文件读取续播点
    def _read_resume_from_temp(self):
        try:
            if not os.path.exists(RESUME_TEMP_FILE):
                self.log("临时文件不存在，返回0")
                return 0
            with open(RESUME_TEMP_FILE, 'r') as f:
                content = f.read().strip()
                return int(content) if content.isdigit() else 0
        except Exception as e:
            self.log(f"读取临时文件失败: {str(e)}")
            return 0

    def _get_info_delay_param(self):
        try:
            param_val = xbmc.getInfoLabel("Skin.String(info_delay)").strip()
            if not param_val:
                self.log("Skin.String(info_delay) parameter does not exist or is empty")
                return ""
            self.log(f"Read Skin.String(info_delay): {param_val}")
            return param_val
        except Exception as e:
            self.log(f"Failed to read Skin.String(info_delay): {str(e)}, treated as empty value")
            return ""

    def _set_info_delay_param(self, value):
        try:
            value_str = str(value).strip()
            xbmc.executebuiltin(f'Skin.SetString(info_delay,{value_str})')
            self.log(f"Skin.String(info_delay) set to: {value_str}")
        except Exception as e:
            self.log(f"Failed to set Skin.String(info_delay): {str(e)}")

    def _set_resumeselect_param(self, value):
        try:
            value_str = str(value).strip()
            xbmc.executebuiltin(f'Skin.SetString(resumeselect,{value_str})')
            self.log(f"Skin.String(resumeselect) set to: {value_str}")
        except Exception as e:
            self.log(f"Failed to set Skin.String(resumeselect): {str(e)}")

    def _check_video_info_window(self):
        is_info_window = xbmc.getCondVisibility("Window.IsVisible(MovieInformation)") or \
                        xbmc.getCondVisibility("Window.IsVisible(DialogVideoInfo.xml)")
        self.log(f"Is in video info window: {is_info_window}")
        return is_info_window

    def _check_iso_file(self):
        # 插件项的 Filename 为空，必须回退到 FilenameAndPath 再判断
        target = self.current_filename or self.current_file_path
        is_match = re.search(r'\.iso($|[?#&])', target, re.IGNORECASE) is not None
        self.log(f"ISO file check result: {is_match} (File: {self._shorten(target)})")
        return is_match

    def _check_resumable(self):
        is_resumable = xbmc.getCondVisibility("ListItem.IsResumable")
        self.log(f"File resumable check result: {is_resumable}")
        return is_resumable

    def _is_no_or_libreelec_core(self):
        """
        检测当前系统是否为 NO 或 LibreELEC 核心。
        方法：检查 /etc/release 文件内容中的 PRETTY_NAME, COREELEC_ARCH, DISTRO_ARCH 字段。
        """
        release_file = "/etc/os-release"
        if not xbmcvfs.exists(release_file):
            self.log(f"Release file not found: {release_file}, assuming standard core.")
            return False

        try:
            # xbmcvfs.File 用于读取虚拟文件系统文件
            with xbmcvfs.File(release_file, 'r') as f:
                content = f.read()
            
            if not content:
                self.log("Release file is empty.")
                return False

            # 转换为小写进行不区分大小写的匹配
            content_lower = content.lower()
            
            # 定义需要检查的字段关键字
            keywords = ["pretty_name", "coreelec_arch", "distro_arch"]
            target_strings = ["no", "libreelec"]

            for keyword in keywords:
                # 查找字段行，例如 "PRETTY_NAME=..."
                # 使用正则表达式匹配 key=value 格式，处理可能的空格
                pattern = rf'{keyword}\s*=\s*(.*)'
                matches = re.finditer(pattern, content, re.IGNORECASE)
                
                for match in matches:
                    value = match.group(1).strip().lower()
                    # 去除可能的引号
                    value = value.strip('"').strip("'")
                    
                    for target in target_strings:
                        if target in value:
                            self.log(f"Detected NO/LibreELEC core via {keyword}='{match.group(1).strip()}' containing '{target}'")
                            return True
            
            self.log("No NO/LibreELEC indicators found in /etc/release.")
            return False

        except Exception as e:
            self.log(f"Error reading or parsing {release_file}: {str(e)}. Assuming standard core.")
            return False

    def _find_latest_video_db(self):
        """返回当前 Kodi 正在使用的视频数据库绝对路径。

        旧实现按 MyVideos13*/MyVideos14* 前缀 + mtime 取最新；在 Kodi 22
        (MyVideos150.db) 上会把 150 过滤掉而误选 149。现统一交给 kodidb 模块：
        kodi.log 自报版本 -> 数字版本号最大 -> SQLite version 表校验。
        """
        try:
            import sys as _sys
            import os as _os
            _here = _os.path.dirname(_os.path.abspath(__file__))
            if _here not in _sys.path:
                _sys.path.insert(0, _here)
            from kodidb import get_video_db_path
            return get_video_db_path(logger=self.log)
        except Exception as e:
            self.log(f"kodidb module unavailable, using inline fallback: {e}")

        # 兜底：模块缺失时按数字版本号（而非字符串前缀或 mtime）取最大
        try:
            db_dir = xbmcvfs.translatePath("special://userdata/Database/")
            if not db_dir or not xbmcvfs.exists(db_dir):
                return None
            _, files = xbmcvfs.listdir(db_dir)
            found = []
            for name in files:
                m = re.match(r"^MyVideos(\d+)\.db$", name)
                if m:
                    found.append((int(m.group(1)),
                                  xbmcvfs.translatePath(os.path.join(db_dir, name))))
            if not found:
                return None
            found.sort(reverse=True, key=lambda x: x[0])
            self.log(f"Fallback video database (highest numeric version): {found[0][1]}")
            return found[0][1]
        except Exception as e:
            self.log(f"Fallback video database detection failed: {e}")
            return None

    def _time_str_to_seconds(self, time_str):
        if not time_str:
            self.log("Error: Time string is empty, cannot convert")
            return None
        try:
            parts = list(map(int, time_str.split(':')))
            if len(parts) == 2:
                parts = [0] + parts
            elif len(parts) != 3:
                self.log(f"Error: Invalid time format (need HH:MM:SS or MM:SS) - {time_str}")
                return None

            hours, minutes, seconds = parts
            if minutes >= 60 or seconds >= 60:
                self.log(f"Error: Invalid time value (minutes/seconds cannot be ≥60) - {time_str}")
                return None
            
            total_seconds = hours * 3600 + minutes * 60 + seconds
            self.log(f"Time conversion: {time_str} → {total_seconds} seconds")
            return total_seconds
        except (ValueError, AttributeError) as e:
            self.log(f"Time conversion failed: {str(e)} (Input: {time_str})")
            return None

    def _get_file_ids(self):
        """
        在 MyVideos 数据库中定位当前列表项对应的 idFile。

        关键约束（曾导致严重 bug）：
        plugin:// 列表项的 ListItem.Filename 通常为空串。若把它直接拼进
        LIKE '%...%'，模式会退化成 '%%'，SQLite 会返回 files 表的**全部行**，
        随后从一堆无关文件里各捞出一个"续播点"，最终 seek 到别人的进度。

        因此：
        1) 空串/过短串一律不允许进入匹配；
        2) 优先精确匹配，插件链接再用 URL 中的身份标识（file_id/link_id/网盘 fid 等）定位；
        3) 每级匹配的结果都要回表校验，匹配不确定时返回空列表（宁可不续播，也不猜）。
        """
        if not self.video_db_path or not xbmcvfs.exists(self.video_db_path):
            self.log("Error: Invalid database path")
            return []

        keys = self._collect_match_keys()
        if not keys:
            self.log("Error: 无可用匹配键（ListItem.Filename 与 FilenameAndPath 均为空或过短），放弃数据库匹配")
            return []

        file_ids = []
        try:
            conn = sqlite3.connect(self.video_db_path)
            cursor = conn.cursor()
            columns = self._get_match_columns(cursor)
            self.log(f"用于匹配的数据库列: {columns}")

            # ---- 第一级：精确匹配 ----
            for key, tag in keys:
                found = self._query_ids(cursor, columns, key, fuzzy=False)
                if found:
                    file_ids = found
                    self.log(f"精确匹配命中 idFile={found} (来源: {tag}, 键: {self._shorten(key)})")
                    break

            # ---- 第二级：插件链接按 URL 身份标识片段匹配 ----
            if not file_ids:
                for key, tag in keys:
                    if not key.lower().startswith(PLUGIN_SCHEMES):
                        continue
                    self.log(f"精确匹配未命中，尝试解析插件链接身份标识 ({tag})")
                    for token, token_tag in self._extract_identity_tokens(key):
                        found = self._query_ids(cursor, columns, token, fuzzy=True)
                        if not found:
                            continue
                        verified = self._verify_ids(cursor, columns, token, found)
                        self.log(f"标识片段 [{token_tag}={self._shorten(token)}] 命中 {len(found)} 行，校验后剩 {len(verified)} 行")
                        if len(verified) == 1:
                            file_ids = verified
                            self.log(f"标识片段匹配成功: idFile={file_ids[0]}")
                            break
                        if len(verified) > 1:
                            self.log(f"标识片段匹配到多个候选 idFile={verified}，判定为不唯一，放弃该标识")
                    if file_ids:
                        break

            # ---- 第三级：文件名尾部匹配（应对路径前缀变化，如 smb:// 与 //） ----
            if not file_ids:
                for key, tag in keys:
                    if key.lower().startswith(PLUGIN_SCHEMES):
                        continue
                    tail = key.rsplit("/", 1)[-1]
                    if len(tail) < MIN_TOKEN_LEN:
                        continue
                    found = self._query_ids(cursor, columns, tail, fuzzy=True)
                    verified = self._verify_ids_by_suffix(cursor, columns, tail, found)
                    if len(verified) == 1:
                        file_ids = verified
                        self.log(f"文件名尾部匹配成功: idFile={file_ids[0]} (键: {self._shorten(tail)}, 来源: {tag})")
                        break
                    if len(verified) > 1:
                        self.log(f"文件名 '{self._shorten(tail)}' 匹配到多个 idFile={verified}，判定为不唯一，放弃")
                    else:
                        self.log(f"文件名尾部匹配未命中: {self._shorten(tail)}")

            conn.close()

            if len(file_ids) > 1:
                self.log(f"警告: 最终匹配到多个 idFile={file_ids}（bookmark 表每个文件仅有一条 type=1 记录，续播点可能不准确）")
            elif not file_ids:
                self.log("未在数据库中定位到当前列表项，按'无续播点'处理（从头播放）")

            self.log(f"Queried idFile list: {file_ids}")
        except Exception as e:
            self.log(f"Failed to query idFile: {str(e)}")

        return file_ids

    def _collect_match_keys(self):
        """收集候选匹配键，按可靠性排序；空串与过短串直接丢弃"""
        keys = []

        def add(raw, tag):
            if not raw:
                return
            value = self._normalize_path(raw)
            # 空串是本次 bug 的元凶：绝不能让它走到 LIKE 分支
            if len(value) < MIN_TOKEN_LEN:
                self.log(f"匹配键过短已丢弃 ({tag}): '{value}'")
                return
            if value not in [k for k, _ in keys]:
                keys.append((value, tag))

        add(self.current_filename, "ListItem.Filename")
        add(self.current_file_path, "ListItem.FilenameAndPath")
        return keys

    def _normalize_path(self, path):
        return path.strip().replace("\\", "/")

    def _like_escape(self, text):
        """转义 LIKE 通配符，避免 _ 与 % 把匹配范围放大"""
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def _shorten(self, text, limit=80):
        text = str(text)
        return text if len(text) <= limit else f"{text[:limit]}...({len(text)}字符)"

    def _extract_identity_tokens(self, url):
        """从 plugin:// 链接的查询参数中提取强身份标识，按可靠性排序"""
        tokens = []
        try:
            query = parse_qs(urlparse(url).query)
        except Exception as e:
            self.log(f"解析插件链接参数失败: {str(e)}")
            return tokens

        def add(value, tag):
            value = unquote_plus(str(value)).strip()
            if len(value) >= MIN_TOKEN_LEN and (value, tag) not in tokens:
                tokens.append((value, tag))

        # 网盘真实地址：通常带提取码/文件 id，区分度最高
        for value in query.get("url", []):
            decoded = unquote_plus(str(value)).strip()
            add(decoded, "param:url")
            # 115 等网盘的 fid/cid/pick_code 单独抽出，命中面更小、更可靠
            for match in re.finditer(r'(?:^|[?&#])(fid|cid|pick_code)=([A-Za-z0-9]+)', decoded):
                add(match.group(2), f"netdisk:{match.group(1)}")

        for key in STRONG_ID_PARAMS:
            for value in query.get(key, []):
                add(value, f"param:{key}")

        # 文件名放在最后：单独用它匹配风险较高，仅作为兜底候选
        for value in query.get("file_name", []) + query.get("filename", []):
            add(value, "param:file_name")

        return tokens

    def _get_match_columns(self, cursor):
        """检测 files 表中可用于匹配的列，兼容不同 Kodi 版本的表结构"""
        preferred = ["strFilename", "strPath", "c08"]
        try:
            cursor.execute("PRAGMA table_info(files)")
            existing = [row[1] for row in cursor.fetchall()]
        except Exception:
            existing = []
        if existing:
            columns = [c for c in preferred if c in existing]
            if columns:
                return columns
        return ["strFilename"]

    def _query_ids(self, cursor, columns, key, fuzzy=False):
        """按精确或模糊条件查询 idFile"""
        key = (key or "").strip()
        if len(key) < MIN_TOKEN_LEN:
            return []

        conditions, params = [], []
        for column in columns:
            if fuzzy:
                conditions.append(f"{column} LIKE ? ESCAPE '\\'")
                params.append(f"%{self._like_escape(key)}%")
            else:
                conditions.append(f"{column} = ?")
                params.append(key)

        try:
            cursor.execute(
                f"SELECT idFile FROM files WHERE {' OR '.join(conditions)}",
                params
            )
            return [row[0] for row in cursor.fetchall()]
        except Exception as e:
            self.log(f"查询 idFile 失败: {str(e)}")
            return []

    def _fetch_rows(self, cursor, columns, file_ids):
        if not file_ids:
            return []
        placeholders = ",".join("?" * len(file_ids))
        try:
            cursor.execute(
                f"SELECT idFile, {', '.join(columns)} FROM files WHERE idFile IN ({placeholders})",
                list(file_ids)
            )
            return cursor.fetchall()
        except Exception as e:
            self.log(f"回表校验失败: {str(e)}")
            return []

    def _verify_ids(self, cursor, columns, token, file_ids):
        """校验候选行确实包含目标标识，剔除 LIKE 通配符造成的误命中"""
        rows = self._fetch_rows(cursor, columns, file_ids)
        low = token.lower()
        return [row[0] for row in rows if any(low in str(value or "").lower() for value in row[1:])]

    def _verify_ids_by_suffix(self, cursor, columns, suffix, file_ids):
        """校验候选行的路径确实以目标文件名结尾"""
        rows = self._fetch_rows(cursor, columns, file_ids)
        low = suffix.lower()
        verified = []
        for row in rows:
            for value in row[1:]:
                text = str(value or "").replace("\\", "/").lower()
                if text.endswith(low) or text.endswith(low + "/"):
                    verified.append(row[0])
                    break
        return verified

    def _get_resume_points_by_file_ids(self, file_ids):
        resume_points = []
        if not self.video_db_path or not file_ids:
            self.log("Error: Invalid database path or empty idFile")
            return resume_points

        try:
            conn = sqlite3.connect(self.video_db_path)
            cursor = conn.cursor()

            for file_id in file_ids:
                cursor.execute(
                    "SELECT timeInSeconds FROM bookmark WHERE idFile = ? AND timeInSeconds IS NOT NULL AND type = 1",
                    (file_id,)
                )
                results = cursor.fetchall()
                if results:
                    for result in results:
                        if result[0] is not None:
                            resume_time = round(float(result[0]))
                            resume_points.append(resume_time)
                            self.log(f"idFile={file_id} Found type=1 resume point: {resume_time} seconds")

            conn.close()
        except Exception as e:
            self.log(f"Failed to query resume points: {str(e)}")

        return resume_points

    def _media_basename(self, path):
        """取媒体文件名用于宽松比对。

        Kodi 对 ISO/BluRay 源常返回 bluray://udf%3a%2f%2f%252fstorage%2f...%2fxxx.iso
        /BDMV/PLAYLIST/00002.mpls 这类多重转义的伪协议路径，与列表项的
        /storage/.../xxx.iso 看起来完全不同，实则同一文件。这里反复 URL 解码后
        截取到 .iso 为止的文件名，避免把合法结果误判为串号。
        """
        value = str(path or "").strip()
        for _ in range(5):
            decoded = unquote(value)
            if decoded == value:
                break
            value = decoded
        value = value.replace("\\", "/").rstrip("/")
        idx = value.lower().find(".iso")
        if idx != -1:
            start = value.rfind("/", 0, idx)
            return value[start + 1: idx + 4].lower()
        return value.rsplit("/", 1)[-1].lower()

    def _get_resume_via_jsonrpc(self):
        """已入库影片的快捷路径：凭 ListItem.DBID 用 JSON-RPC 直接取续播点。

        相比原先手工定位 MyVideos*.db、再靠文件名/插件 URL 猜 idFile 的流程，
        dbid 本身就是库内主键，一次 VideoLibrary.GetXxxDetails(resume) 即可拿到
        精确 bookmark；同时顺带取回 runtime，供 PercentPlayed 估算兜底复用。

        返回：续播秒数（>0 才有效），失败返回 None。
        """
        try:
            dbid_str = (xbmc.getInfoLabel("ListItem.DBID") or "").strip()
        except Exception as e:
            self.log(f"读取 ListItem.DBID 失败: {e}")
            return None
        try:
            dbtype = (xbmc.getInfoLabel("ListItem.DBTYPE") or "").strip().lower()
        except Exception:
            dbtype = ""

        if not dbid_str.isdigit() or int(dbid_str) <= 0:
            self.log(f"ListItem.DBID 非库内条目（'{dbid_str}'），跳过 JSON-RPC 快捷路径")
            return None

        dbid = int(dbid_str)
        # (method, 主键参数名, result 中的 details 键)
        details_map = {
            "movie":      ("VideoLibrary.GetMovieDetails",      "movieid",      "moviedetails"),
            "episode":    ("VideoLibrary.GetEpisodeDetails",    "episodeid",    "episodedetails"),
            "musicvideo": ("VideoLibrary.GetMusicVideoDetails", "musicvideoid", "musicvideodetails"),
        }
        if dbtype in details_map:
            candidates = [(dbtype, details_map[dbtype])]
            self.log(f"ListItem.DBTYPE={dbtype}, DBID={dbid}")
        elif dbtype:
            # tvshow/season 等非直接播放类型：其 id 可能与 movieid 同号，绝不能乱试
            self.log(f"ListItem.DBTYPE='{dbtype}' 非可直接播放类型，跳过 JSON-RPC 快捷路径")
            return None
        else:
            # DBTYPE 缺失时按常见概率依次尝试，并用返回的文件路径校验，防止 dbid 串号
            candidates = list(details_map.items())
            self.log(f"ListItem.DBTYPE 为空，DBID={dbid}，依次尝试影片/剧集/MV 接口")

        # DBTYPE 明确时 dbid 就是该类库表的主键，不存在串号风险，无需再取 file 校验；
        # 只有 DBTYPE 缺失、需要遍历多个接口时，才取 file 做宽松身份比对。
        need_file_check = not dbtype
        for item_type, (method, id_key, details_key) in candidates:
            props = ["resume", "runtime"] + (["file"] if need_file_check else [])
            request = {
                "jsonrpc": "2.0",
                "method": method,
                "params": {id_key: dbid, "properties": props},
                "id": 1,
            }
            try:
                raw = xbmc.executeJSONRPC(json.dumps(request))
                data = json.loads(raw)
            except Exception as e:
                self.log(f"JSON-RPC {method} 调用失败: {e}")
                continue

            if "error" in data:
                self.log(f"JSON-RPC {method} 返回错误: {data.get('error')}")
                continue

            details = (data.get("result") or {}).get(details_key) or {}
            if not details:
                continue

            # ---- 仅在 DBTYPE 缺失时做宽松校验；bluray:// 伪协议需解码后再比 ----
            if need_file_check:
                file_value = str(details.get("file") or "").strip()
                targets = [t for t in (self.current_filename, self.current_file_path) if t]
                if file_value and targets:
                    file_base = self._media_basename(file_value)
                    if not any(file_base == self._media_basename(t) for t in targets):
                        self.log(f"JSON-RPC {method} 返回文件 '{self._shorten(file_value)}' 与当前列表项不符，跳过（防止 dbid 串号）")
                        continue

            # ---- 缓存总时长，供 PercentPlayed 估算使用 ----
            resume_info = details.get("resume") or {}
            runtime = details.get("runtime") or resume_info.get("total")
            try:
                if runtime and float(runtime) > 0:
                    self.runtime_seconds = round(float(runtime))
            except (TypeError, ValueError):
                pass

            position = resume_info.get("position")
            try:
                if position is not None and float(position) > 0:
                    resume_time = round(float(position))
                    self.resume_source = f"JSON-RPC({method})"
                    self.log(f"JSON-RPC 命中精确续播点: {method}, dbid={dbid}, {resume_time} 秒（总时长 {self.runtime_seconds} 秒）")
                    return resume_time
            except (TypeError, ValueError):
                pass

            self.log(f"JSON-RPC {method} 未返回有效 position（resume={resume_info}），继续尝试")

        self.log("JSON-RPC 未取得续播点，转入数据库 / 百分比兜底")
        return None

    def _calc_theoretical_resume_time(self):
        try:
            percent_str = (xbmc.getInfoLabel("ListItem.PercentPlayed") or "").strip()
            if not percent_str or percent_str == "NaN":
                self.log(f"Error: Invalid progress - {percent_str}")
                return None
            percent_played = float(percent_str) / 100

            # 优先用列表标签的 Duration，标签缺失时回退到 JSON-RPC 取回的 runtime
            total_seconds = None
            duration_str = (xbmc.getInfoLabel("ListItem.Duration") or "").strip()
            if duration_str:
                total_seconds = self._time_str_to_seconds(duration_str)
            if not total_seconds and self.runtime_seconds:
                self.log(f"ListItem.Duration 不可用，改用 JSON-RPC runtime: {self.runtime_seconds} 秒")
                total_seconds = self.runtime_seconds
            if not total_seconds:
                self.log("Error: Video duration is empty (ListItem.Duration 与 JSON-RPC runtime 均无有效值)")
                return None

            theoretical_time = round(percent_played * total_seconds)
            self.log(f"Theoretical resume time: {percent_str}% × {total_seconds} seconds = {theoretical_time} seconds")
            return theoretical_time
        except (ValueError, TypeError) as e:
            self.log(f"Failed to calculate theoretical resume time: {str(e)}")
            return None

    def _approx_resume_time(self):
        """拿不到精确 bookmark 时的兜底：用 ListItem.PercentPlayed × 总时长估算。

        只在 JSON-RPC 与数据库精确查询都失败后启用，避免"有播放进度却直接播放失败"。
        """
        theoretical = self.theoretical_time
        if not theoretical or theoretical <= 0:
            # 列表信息标签可能在脚本启动后才刷新，这里重试一次
            theoretical = self._calc_theoretical_resume_time()
        if theoretical and theoretical > 0:
            self.resume_source = "ListItem.PercentPlayed 估算"
            self.log(f"使用 PercentPlayed 估算的近似续播点: {theoretical} 秒")
            return theoretical
        self.log("PercentPlayed 也无法给出有效进度（为空/NaN/0）")
        return None

    def _select_closest_resume_point(self, resume_points):
        if len(resume_points) == 0:
            self.log("No available resume points")
            return None
        elif len(resume_points) == 1:
            selected = resume_points[0]
            self.log(f"Only 1 type=1 resume point, selected directly: {selected} seconds")
            return selected

        if self.theoretical_time_failed:
            shortest_time = min(resume_points)
            self.log(f"Theoretical resume time calculation failed, selecting shortest resume point: {shortest_time} seconds")
            return shortest_time

        if not self.theoretical_time:
            self.log("Error: Invalid theoretical resume time, cannot filter multiple resume points")
            return None

        closest_time = min(resume_points, key=lambda x: abs(x - self.theoretical_time))
        diff = abs(closest_time - self.theoretical_time)
        self.log(f"Multiple type=1 resume points filtered: Theoretical {self.theoretical_time} seconds → Selected {closest_time} seconds (Difference: {diff} seconds)")
        return closest_time

    def _handle_error(self, error_msg):
        self.log(f"Error handling: {error_msg}")
        # 错误时清空临时文件
        self._write_resume_to_temp(0)
        
        if self.in_video_info:
            self.log("In video info window, execute SendClick(8)")
            xbmc.executebuiltin('SendClick(8)')
        
        self.log("Cannot get valid resume point, exiting")
        time.sleep(0.2)
        raise SystemExit()

    def wait_for_fullscreen(self):
        """
        等待全屏播放窗口出现，最长等待40秒
        期间如果检测到DialogSelect窗口，暂停计时，窗口消失后重新计时
        """
        timeout_ticks = 0
        select_dialog_visible = False
        
        self.log(f"开始等待全屏播放窗口（最长{int(FULLSCREEN_TIMEOUT_TICKS * 0.1)}秒）")
        
        while timeout_ticks < FULLSCREEN_TIMEOUT_TICKS:
            # 检查是否需要退出
            if self.monitor.abortRequested():
                self.log("程序请求退出，停止等待全屏")
                return False
            
            # 检查全屏窗口是否已出现
            if xbmc.getCondVisibility("Window.IsVisible(FullscreenVideo)"):
                self.log("全屏播放窗口已显示")
                return True
            
            # 检查DialogSelect窗口状态
            current_select_visible = xbmc.getCondVisibility(f"Window.IsVisible({SELECT_DIALOG_ID})") or \
                                    xbmc.getCondVisibility(f"Window.IsVisible({SELECT_DIALOG_XML})")
            
            if current_select_visible:
                if not select_dialog_visible:
                    select_dialog_visible = True
                    self.log(f"检测到{SELECT_DIALOG_XML}(id={SELECT_DIALOG_ID})，暂停等待计时")
            else:
                if select_dialog_visible:
                    select_dialog_visible = False
                    self.log(f"{SELECT_DIALOG_XML}(id={SELECT_DIALOG_ID})已关闭，恢复等待计时")
            
            if not current_select_visible:
                timeout_ticks += 1
                if timeout_ticks % 100 == 0:
                    elapsed_seconds = timeout_ticks * 0.1
                    self.log(f"等待全屏中... 已等待{elapsed_seconds:.1f}秒")
            
            time.sleep(0.1)
        
        self.log(f"等待全屏播放窗口超时（已等待{int(FULLSCREEN_TIMEOUT_TICKS * 0.1)}秒）")
        return False

    def _check_fullscreen_and_seek(self):
        temp_resume = self._read_resume_from_temp()
        
        if self.seek_executed or temp_resume == 0:
            self.log("Seek操作已执行或续播点已清零，跳过")
            return

        if self.wait_for_fullscreen() and temp_resume > 0:
            self.log(f"执行seek操作，跳转到 {temp_resume} 秒")
            xbmc.executebuiltin(f'Seek({temp_resume})')
            
            self._write_resume_to_temp(0)
            self.seek_executed = True
            self.log("临时文件续播点已清零，防止重复执行seek")
        else:
            self.log("未检测到全屏播放窗口或无有效续播点，跳过seek操作")

    def _wait_for_contextmenu(self, timeout=5):
        start_time = time.time()
        self.log("开始监控上下文菜单是否弹出")
        
        while time.time() - start_time < timeout:
            if xbmc.getCondVisibility("Window.IsVisible(contextmenu)") or \
               xbmc.getCondVisibility("Window.IsVisible(DialogContextMenu)"):
                self.log("上下文菜单已弹出")
                return True
            time.sleep(0.02)
            if self.monitor.abortRequested():
                self.log("程序请求退出，停止监控上下文菜单")
                return False
        
        self.log(f"上下文菜单监控超时（{timeout}秒内未弹出）")
        return False

    def _get_file_path(self):
        file_path = xbmc.getInfoLabel("ListItem.FilenameAndPath").strip()
        self.log(f"文件完整路径 (FilenameAndPath): {file_path}")
        return file_path

    def _is_home_window(self):
        current_window_id = xbmcgui.getCurrentWindowId()
        current_window_file = xbmc.getInfoLabel("Window.Property(xmlfile)").strip()
        is_home = (current_window_id == WINDOW_HOME_ID) and (current_window_file == WINDOW_HOME_FILE)
        self.log(f"是否为Home窗口 (ID:{WINDOW_HOME_ID}, File:{WINDOW_HOME_FILE}): {is_home}")
        return is_home

    def _handle_folder_play(self):
        self.log("检测到'folderplay'参数，开始特殊处理")
        
        time.sleep(0.3)
        
        self.log("执行模拟确认按键")
        xbmc.executebuiltin('Action(select)')
        time.sleep(0.2)
        
        if xbmc.getCondVisibility("Window.IsVisible(MovieInformation)") or \
           xbmc.getCondVisibility("Window.IsVisible(DialogVideoInfo.xml)"):
            self.log("检测到电影信息窗口，执行SendClick(8)")
            xbmc.executebuiltin('SendClick(8)')
            time.sleep(0.2)
            
            if self._wait_for_contextmenu():
                self.log("检测到上下文菜单，执行SendClick(1002)")
                xbmc.executebuiltin('SendClick(1002)')
                time.sleep(0.2)
                self._check_fullscreen_and_seek()
            else:
                self.log("电影信息窗口后未检测到上下文菜单")
        else:
            self.log("未检测到电影信息窗口，执行SendClick(1002)")
            xbmc.executebuiltin('SendClick(1002)')
            time.sleep(0.2)
            self._check_fullscreen_and_seek()

    def _show_contextmenu_choices(self):
        self._set_resumeselect_param(1)
        threading.Thread(target=lambda: [time.sleep(2), self._set_resumeselect_param(0)], daemon=True).start()

        dialog = xbmcgui.Dialog()
        choices = [
            f"从{self.resume_time_hhmmss}播放(可切换字/音)",
            "从头播放"
        ]
        choice = dialog.contextmenu(choices)
        self.log(f"用户选择的上下文菜单选项: {choice}")

        if self._is_home_window():
            if not self.current_file_path:
                self.log("错误: 文件完整路径为空，无法执行相关操作")
                return

            if choice == 0:
                self.log("Home窗口: 执行从有效续播点播放")
                xbmc.executebuiltin(f'PlayMedia({self.current_file_path},noresume)')
                self._write_resume_to_temp(self.resume_time)
                threading.Thread(target=self._check_fullscreen_and_seek, daemon=True).start()
                time.sleep(1)
            elif choice == 1:
                self.log("Home窗口: 执行从头播放")
                self._write_resume_to_temp(0)
                xbmc.executebuiltin(f'PlayMedia({self.current_file_path},noresume)')
                time.sleep(1)
            else:
                self.log("Home窗口: 用户取消选择")
                self._write_resume_to_temp(0)
        else:
            if choice == 0:
                self.log("非Home窗口: 执行从有效续播点播放")
                self._write_resume_to_temp(self.resume_time)
                if self.in_video_info:
                    self.log("在电影详情页，执行SendClick(8)")
                    xbmc.executebuiltin('SendClick(8)')
                    time.sleep(0.05)
                    
                    if self._wait_for_contextmenu():
                        self.log("检测到新上下文菜单，执行SendClick(1002)")
                        xbmc.executebuiltin('SendClick(1002)')
                        threading.Thread(target=self._check_fullscreen_and_seek, daemon=True).start()
                    else:
                        self.log("上下文菜单未弹出，停止处理")
                        self._write_resume_to_temp(0)
                        return
                else:
                    xbmc.executebuiltin('Action(ContextMenu)')
                    time.sleep(0.2)
                    xbmc.executebuiltin('Action(Down)')
                    time.sleep(0.1)
                    xbmc.executebuiltin('Action(Select)')
                    threading.Thread(target=self._check_fullscreen_and_seek, daemon=True).start()
                
            elif choice == 1:
                self.log("非Home窗口: 执行从头播放")
                self._write_resume_to_temp(0)
                if self.in_video_info:
                    self.log("在电影详情页，执行SendClick(8)")
                    xbmc.executebuiltin('SendClick(8)')
                    time.sleep(0.5)
                    
                    if self._wait_for_contextmenu():
                        self.log("检测到新上下文菜单，执行SendClick(1002)")
                        xbmc.executebuiltin('SendClick(1002)')
                        time.sleep(0.2)
                        time.sleep(5)
                    else:
                        self.log("上下文菜单未弹出，停止处理")
                        return
                else:
                    xbmc.executebuiltin('Action(ContextMenu)')
                    time.sleep(0.2)
                    xbmc.executebuiltin('Action(Down)')
                    time.sleep(0.1)
                    xbmc.executebuiltin('Action(Down)')
                    time.sleep(0.1)
                    xbmc.executebuiltin('Action(Select)')
                    time.sleep(1)
            else:
                self.log("非Home窗口: 用户取消选择")
                self._write_resume_to_temp(0)

    def run(self):
        try:
            self.log(f"Skin.String(info_delay) 为 '{self.info_delay}', 不影响脚本运行")
            self.log("=" * 50)
            self.log(f"脚本开始运行 (路径: {SCRIPT_PATH})")
            self.log(f"检测到的参数: {self.args}")
            self.log("=" * 50)

            if self._is_home_window() and not self.is_resumable:
                self.log("Home窗口且文件不可续播: 直接执行播放")
                self._write_resume_to_temp(0)
                if self.current_file_path:
                    xbmc.executebuiltin(f'PlayMedia({self.current_file_path})')
                    time.sleep(1)
                else:
                    self.log("错误: 文件路径为空，无法直接播放")
                return

            if not (self.in_video_info or self.is_resumable):
                if self.in_video_info:
                    self.log("在视频信息窗口，跳过ISO和可续播检查")
                else:
                    self.log("未满足核心条件（不可续播且不在视频信息窗口），退出")
                self._write_resume_to_temp(0)
                return

            # ---- 1) 已入库影片：凭 dbid 走 JSON-RPC，一次调用直接取精确续播点 ----
            resume_time = self._get_resume_via_jsonrpc()

            # JSON-RPC 可能补回了 runtime，刷新一次百分比估算值（用于多续播点筛选/兜底）
            if self.runtime_seconds and self.theoretical_time_failed:
                self.theoretical_time = self._calc_theoretical_resume_time()
                self.theoretical_time_failed = self.theoretical_time is None

            # ---- 2) JSON-RPC 未命中：沿用原有的数据库 idFile / bookmark 精确查询 ----
            if not resume_time:
                file_ids = self._get_file_ids()
                if file_ids:
                    resume_points = self._get_resume_points_by_file_ids(file_ids)
                    if resume_points:
                        candidate = self._select_closest_resume_point(resume_points)
                        if candidate and candidate > 0:
                            resume_time = candidate
                            self.resume_source = "数据库 bookmark"
                        else:
                            self.log("数据库续播点筛选结果无效，继续尝试百分比兜底")
                else:
                    self.log("未查询到匹配的 idFile，继续尝试百分比兜底")

            # ---- 3) 仍无精确续播点：用 PercentPlayed 估算，不再直接播放失败 ----
            if not resume_time:
                resume_time = self._approx_resume_time()

            if not resume_time:
                self._handle_error("精确续播点与 PercentPlayed 估算均不可用")
                return

            self.resume_time = resume_time
            self.log(f"最终采用的续播点: {self.resume_time} 秒（来源: {self.resume_source}）")

            self.resume_time_hhmmss = time.strftime('%H:%M:%S', time.gmtime(self.resume_time))
            self.log(f"最终有效的续播点: {self.resume_time} 秒 ({self.resume_time_hhmmss})")
            
            self._write_resume_to_temp(self.resume_time)

            if self.is_folder_play:
                self._handle_folder_play()
            else:
                self._show_contextmenu_choices()

            self.log("脚本运行完成并退出")
            self.log("=" * 50)
        finally:
            # 脚本结束时的清理工作可以在这里添加，如果需要的话
            pass

if __name__ == "__main__":
    extractor = ISOResumeExtractor()
    extractor.run() 