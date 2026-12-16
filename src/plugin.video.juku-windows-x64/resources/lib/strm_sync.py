# -*- coding: utf-8 -*-
"""
远程模式下的本地 STRM 海报墙生成与 Kodi SQLite 数据库极速注入引擎
当插件连接远程独立/Docker Go 守护进程时，由本模块向远端拉取结构化 STRM 清单 (strm_manifest)，
在当前设备本地生成 .strm 文件并直接注入本机 Kodi MyVideos*.db 数据库与 sources.xml。
"""

import os
import re
import json
import time
import shutil
import sqlite3
import xml.etree.ElementTree as ET

try:
    import xbmc
    import xbmcvfs
except ImportError:
    class _MockXbmc:
        LOGINFO = 1
        LOGWARNING = 2
        LOGERROR = 3
        def log(self, msg, level=1):
            pass
        def executeJSONRPC(self, payload):
            return "{}"
    xbmc = _MockXbmc()

    class _MockXbmcVfs:
        def translatePath(self, p):
            return p
    xbmcvfs = _MockXbmcVfs()

from daemon import get_effective_profile_dir


def sanitize_filename(name):
    if not name:
        return ""
    cleaned = re.sub(r'[/\\:*?"<>|]', ' ', str(name))
    cleaned = re.sub(r'\s+', ' ', cleaned).strip()
    return cleaned


def is_coreelec_environment():
    try:
        if os.path.exists("/etc/os-release"):
            with open("/etc/os-release", "r", encoding="utf-8", errors="ignore") as f:
                content = f.read().lower()
                if "coreelec" in content or "libreelec" in content:
                    return True
    except Exception:
        pass
    try:
        if os.path.isdir("/storage/videos"):
            return True
    except Exception:
        pass
    return False


def get_default_strm_root_dir():
    if is_coreelec_environment():
        return "/storage/videos/juku-strm/movies"
    profile_dir = get_effective_profile_dir()
    return os.path.join(profile_dir, "library", "movies")


def get_library_strm_dir(lib_name, custom_root=""):
    clean_name = sanitize_filename(lib_name) or "默认媒体库"
    root_dir = custom_root.strip() if custom_root and str(custom_root).strip() else get_default_strm_root_dir()
    return os.path.join(root_dir, clean_name)


def to_kodi_slash_path(path_str, ensure_trailing_slash=False):
    if not path_str:
        return ""
    res = str(path_str).replace("\\", "/")
    if ensure_trailing_slash and not res.endswith("/"):
        res += "/"
    return res


def locate_kodi_userdata_dirs():
    dirs = []
    seen = set()

    def _add(d):
        if d and isinstance(d, str):
            norm = os.path.normpath(d)
            if os.path.isdir(norm) and norm not in seen:
                seen.add(norm)
                dirs.append(norm)

    try:
        if hasattr(xbmcvfs, "translatePath"):
            sp = xbmcvfs.translatePath("special://userdata")
            if isinstance(sp, str) and not sp.startswith("special://"):
                _add(sp)
    except Exception:
        pass

    # 从 profile_dir 向上推导 userdata 目录
    try:
        prof = get_effective_profile_dir()
        # ~/.kodi/userdata/addon_data/plugin.video.juku-windows-x64 -> ~/.kodi/userdata
        parent1 = os.path.dirname(prof.rstrip("/\\"))
        if os.path.basename(parent1) == "addon_data":
            _add(os.path.dirname(parent1))
    except Exception:
        pass

    home = os.path.expanduser("~")
    candidates = [
        "/storage/.kodi/userdata",
        os.path.join(home, ".kodi", "userdata"),
        os.path.join(home, "Library", "Application Support", "Kodi", "userdata"),
    ]
    for c in candidates:
        _add(c)

    return dirs


def find_active_kodi_video_db(db_dir):
    if not db_dir or not os.path.isdir(db_dir):
        return "", 0
    max_ver = -1
    best_file = ""
    pat = re.compile(r"^MyVideos(\d+)\.db$", re.IGNORECASE)
    try:
        for fn in os.listdir(db_dir):
            m = pat.match(fn)
            if m:
                ver = int(m.group(1))
                if ver > max_ver:
                    max_ver = ver
                    best_file = os.path.join(db_dir, fn)
    except Exception:
        pass
    return best_file, max_ver


def auto_register_kodi_video_source(lib_dir, lib_name, userdata_dirs=None):
    """在本地 Kodi userdata/sources.xml 中自动注册 Movies 与 TVShows 视频源"""
    if userdata_dirs is None:
        userdata_dirs = locate_kodi_userdata_dirs()

    movies_dir = to_kodi_slash_path(os.path.join(lib_dir, "Movies"), ensure_trailing_slash=True)
    tvshows_dir = to_kodi_slash_path(os.path.join(lib_dir, "TVShows"), ensure_trailing_slash=True)

    sources_to_add = [
        (f"巨库 - {lib_name} (电影)", movies_dir),
        (f"巨库 - {lib_name} (剧集)", tvshows_dir),
    ]

    for ud in userdata_dirs:
        sources_xml_path = os.path.join(ud, "sources.xml")
        try:
            if os.path.exists(sources_xml_path):
                tree = ET.parse(sources_xml_path)
                root = tree.getroot()
            else:
                root = ET.Element("sources")
                tree = ET.ElementTree(root)

            video_node = root.find("video")
            if video_node is None:
                video_node = ET.SubElement(root, "video")
                default_node = ET.SubElement(video_node, "default")
                default_node.set("pathversion", "1")

            changed = False
            for src_name, src_path in sources_to_add:
                if not os.path.isdir(src_path.rstrip("/")):
                    continue
                exists = False
                for s in video_node.findall("source"):
                    p_node = s.find("path")
                    if p_node is not None and p_node.text:
                        if to_kodi_slash_path(p_node.text.strip(), True) == src_path:
                            exists = True
                            break
                if not exists:
                    s_el = ET.SubElement(video_node, "source")
                    n_el = ET.SubElement(s_el, "name")
                    n_el.text = src_name
                    p_el = ET.SubElement(s_el, "path")
                    p_el.set("pathversion", "1")
                    p_el.text = src_path
                    allow_el = ET.SubElement(s_el, "allowsharing")
                    allow_el.text = "true"
                    changed = True

            if changed:
                tree.write(sources_xml_path, encoding="utf-8", xml_declaration=True)
        except Exception as e:
            xbmc.log(f"[RemoteStrmSync] 更新 sources.xml 失败 ({sources_xml_path}): {e}", xbmc.LOGWARNING)


def _get_or_create_video_version_type_id(cur, version_name, item_type):
    if not version_name or version_name in ("默认版本", "标准版"):
        return 40400
    cur.execute(
        "SELECT id FROM videoversiontype WHERE name = ? AND itemType = ? LIMIT 1",
        (version_name, item_type),
    )
    row = cur.fetchone()
    if row and row[0]:
        return int(row[0])
    try:
        cur.execute(
            "INSERT INTO videoversiontype (name, owner, itemType) VALUES (?, 1, ?)",
            (version_name, item_type),
        )
        if cur.lastrowid:
            return int(cur.lastrowid)
    except Exception:
        pass
    return 40408


def _inject_stream_details(cur, id_file, stream_details):
    if not stream_details or not isinstance(stream_details, dict):
        return
    sd = stream_details.get("StreamDetails") or stream_details.get("streamdetails") or stream_details
    if not isinstance(sd, dict):
        return
    video = sd.get("Video") or sd.get("video")
    audio = sd.get("Audio") or sd.get("audio")
    if not video and not audio:
        return
    cur.execute("DELETE FROM streamdetails WHERE idFile = ?", (id_file,))
    if isinstance(video, dict):
        codec = video.get("Codec") or video.get("codec") or ""
        aspect = float(video.get("Aspect") or video.get("aspect") or 1.78)
        width = int(video.get("Width") or video.get("width") or 0)
        height = int(video.get("Height") or video.get("height") or 0)
        duration = int(video.get("DurationInSeconds") or video.get("durationinseconds") or 0)
        hdr_type = video.get("HdrType") or video.get("hdrtype") or ""
        cur.execute(
            """INSERT INTO streamdetails
            (idFile, iStreamType, strVideoCodec, fVideoAspect, iVideoWidth, iVideoHeight, iVideoDuration, strHdrType)
            VALUES (?, 0, ?, ?, ?, ?, ?, ?)""",
            (id_file, codec, aspect, width, height, duration, hdr_type),
        )
    if isinstance(audio, dict):
        acodec = audio.get("Codec") or audio.get("codec") or ""
        channels = int(audio.get("Channels") or audio.get("channels") or 2)
        lang = audio.get("Language") or audio.get("language") or ""
        cur.execute(
            """INSERT INTO streamdetails
            (idFile, iStreamType, strAudioCodec, iAudioChannels, strAudioLanguage)
            VALUES (?, 1, ?, ?, ?)""",
            (id_file, acodec, channels, lang),
        )


def _detect_db_capabilities(cur, main_table="movie"):
    caps = {
        "has_original_language": False,
        "has_videoversion": False,
        "has_videoversiontype": False,
        "videoversion_item_type": 0,
        "has_streamdetails": False,
        "has_country": False,
        "has_studio": False,
        "has_actor": False,
        "has_sets": False,
        "has_tag": False,
    }
    try:
        cur.execute(f"PRAGMA table_info({main_table})")
        for row in cur.fetchall():
            if len(row) > 1 and str(row[1]).lower() == "originallanguage":
                caps["has_original_language"] = True
                break
    except Exception:
        pass

    for tbl, key in [
        ("videoversion", "has_videoversion"),
        ("videoversiontype", "has_videoversiontype"),
        ("streamdetails", "has_streamdetails"),
        ("country", "has_country"),
        ("studio", "has_studio"),
        ("actor", "has_actor"),
        ("sets", "has_sets"),
        ("tag", "has_tag"),
    ]:
        try:
            cur.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name=?", (tbl,))
            r = cur.fetchone()
            caps[key] = bool(r and r[0] > 0)
        except Exception:
            pass

    if caps["has_videoversiontype"]:
        try:
            cur.execute("SELECT itemType FROM videoversiontype WHERE id = 40400 LIMIT 1")
            r = cur.fetchone()
            if r and r[0] is not None:
                caps["videoversion_item_type"] = int(r[0])
        except Exception:
            pass

    return caps


def _get_or_create_actor_id(cur, has_actor_table, name, thumb=""):
    name = (name or "").strip()
    if not name or not has_actor_table:
        return 0
    thumb = (thumb or "").strip()
    cur.execute("SELECT actor_id, art_urls FROM actor WHERE name = ? LIMIT 1", (name,))
    row = cur.fetchone()
    a_id = 0
    if not row:
        art_xml = f"<thumb>{thumb}</thumb>" if thumb else ""
        cur.execute("INSERT INTO actor (name, art_urls) VALUES (?, ?)", (name, art_xml))
        a_id = int(cur.lastrowid or 0)
    else:
        a_id = int(row[0])
        existing_urls = row[1] or ""
        if thumb and (not existing_urls or "image.tmdb.org" in existing_urls):
            cur.execute("UPDATE actor SET art_urls = ? WHERE actor_id = ?", (f"<thumb>{thumb}</thumb>", a_id))

    if a_id > 0 and thumb:
        cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'actor' AND type = 'thumb'", (a_id,))
        cur.execute("INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'actor', 'thumb', ?)", (a_id, thumb))
    return a_id


def inject_movies_to_single_db(db_path, movies_sub_dir, items):
    """将远端清单中的电影批量直写注入单个 Kodi MyVideos*.db 数据库"""
    if not items or not db_path or not os.path.exists(db_path):
        return 0

    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        cur = conn.cursor()
        caps = _detect_db_capabilities(cur, "movie")
        root_slash = to_kodi_slash_path(movies_sub_dir, ensure_trailing_slash=True)

        cur.execute("SELECT idPath FROM path WHERE strPath = ? LIMIT 1", (root_slash,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                "INSERT INTO path (strPath, strContent, strScraper, scanRecursive, useFolderNames, noUpdate, exclude) VALUES (?, 'movies', 'metadata.themoviedb.org.python', 1, 1, 0, 0)",
                (root_slash,),
            )
            root_path_id = int(cur.lastrowid or 0)
        else:
            root_path_id = int(row[0])
            cur.execute(
                "UPDATE path SET strContent = 'movies', strScraper = 'metadata.themoviedb.org.python', scanRecursive = 1, useFolderNames = 1 WHERE idPath = ?",
                (root_path_id,),
            )

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        success_count = 0

        for item in items:
            folder_name = item.get("folder_name") or ""
            if not folder_name:
                continue
            movie_dir = os.path.join(movies_sub_dir, folder_name)
            folder_slash = to_kodi_slash_path(movie_dir, ensure_trailing_slash=True)

            cur.execute("SELECT idPath FROM path WHERE strPath = ? LIMIT 1", (folder_slash,))
            r_path = cur.fetchone()
            if not r_path:
                cur.execute(
                    "INSERT INTO path (strPath, strContent, scanRecursive, useFolderNames, noUpdate, exclude, idParentPath) VALUES (?, '', 0, 0, 0, 0, ?)",
                    (folder_slash, root_path_id),
                )
                movie_path_id = int(cur.lastrowid or 0)
            else:
                movie_path_id = int(r_path[0])
                cur.execute("UPDATE path SET idParentPath = ? WHERE idPath = ?", (root_path_id, movie_path_id))

            primary_file = item.get("primary_file") or {}
            primary_fn = primary_file.get("file_name") or ""
            if not primary_fn or not movie_path_id:
                continue

            cur.execute(
                "SELECT idFile FROM files WHERE idPath = ? AND strFilename = ? LIMIT 1",
                (movie_path_id, primary_fn),
            )
            r_file = cur.fetchone()
            if not r_file:
                cur.execute(
                    "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                    (movie_path_id, primary_fn, now_str),
                )
                primary_file_id = int(cur.lastrowid or 0)
            else:
                primary_file_id = int(r_file[0])

            if not primary_file_id:
                continue

            cur.execute("SELECT idMovie FROM movie WHERE idFile = ? LIMIT 1", (primary_file_id,))
            r_mov = cur.fetchone()
            if not r_mov:
                cur.execute("SELECT idMovie FROM movie WHERE c22 = ? LIMIT 1", (folder_slash,))
                r_mov = cur.fetchone()
            movie_id = int(r_mov[0]) if r_mov else 0

            set_id_val = None
            col_name = (item.get("collection_name") or "").strip()
            if col_name and caps["has_sets"]:
                cur.execute("SELECT idSet FROM sets WHERE strSet = ? LIMIT 1", (col_name,))
                r_set = cur.fetchone()
                if not r_set:
                    cur.execute("INSERT INTO sets (strSet, strOverview) VALUES (?, '')", (col_name,))
                    set_id = int(cur.lastrowid or 0)
                else:
                    set_id = int(r_set[0])
                if set_id > 0:
                    set_id_val = set_id
                    if item.get("collection_poster"):
                        cur.execute(
                            "INSERT OR IGNORE INTO art (media_id, media_type, type, url) VALUES (?, 'set', 'poster', ?)",
                            (set_id, item["collection_poster"]),
                        )
                    if item.get("collection_backdrop"):
                        cur.execute(
                            "INSERT OR IGNORE INTO art (media_id, media_type, type, url) VALUES (?, 'set', 'fanart', ?)",
                            (set_id, item["collection_backdrop"]),
                        )

            title = item.get("title") or ""
            summary = item.get("summary") or ""
            tagline = item.get("tagline") or ""
            c04_val = item.get("c04_rating") or ""
            writers_str = item.get("writers_str") or ""
            year = item.get("year") or ""
            thumb_xml = item.get("thumb_xml") or ""
            duration_sec = str(int(item.get("duration_seconds") or 0))
            mpaa_cert = item.get("mpaa_cert") or ""
            genres_str = item.get("genres_str") or ""
            directors_str = item.get("directors_str") or ""
            orig_name = item.get("original_name") or ""
            studios_str = item.get("studios_str") or ""
            fanart_xml = item.get("fanart_xml") or ""
            countries_str = item.get("countries_str") or ""
            premiered = item.get("premiered") or year
            orig_lang = item.get("original_language") or ""
            root_path_str = str(root_path_id)

            if movie_id > 0:
                if caps["has_original_language"]:
                    cur.execute(
                        """UPDATE movie SET idFile=?, c00=?, c01=?, c02=?, c03=?, c04=?, c06=?, c07=?, c08=?, c10=?, c11=?, c12=?, c14=?, c15=?, c16=?, c18=?, c20=?, c21=?, c22=?, c23=?, idSet=?, premiered=?, originalLanguage=? WHERE idMovie=?""",
                        (
                            primary_file_id, title, summary, summary, tagline, c04_val, writers_str, year,
                            thumb_xml, title, duration_sec, mpaa_cert, genres_str, directors_str, orig_name,
                            studios_str, fanart_xml, countries_str, folder_slash, root_path_str, set_id_val,
                            premiered, orig_lang, movie_id,
                        ),
                    )
                else:
                    cur.execute(
                        """UPDATE movie SET idFile=?, c00=?, c01=?, c02=?, c03=?, c04=?, c06=?, c07=?, c08=?, c10=?, c11=?, c12=?, c14=?, c15=?, c16=?, c18=?, c20=?, c21=?, c22=?, c23=?, idSet=?, premiered=? WHERE idMovie=?""",
                        (
                            primary_file_id, title, summary, summary, tagline, c04_val, writers_str, year,
                            thumb_xml, title, duration_sec, mpaa_cert, genres_str, directors_str, orig_name,
                            studios_str, fanart_xml, countries_str, folder_slash, root_path_str, set_id_val,
                            premiered, movie_id,
                        ),
                    )
            else:
                if caps["has_original_language"]:
                    cur.execute(
                        """INSERT INTO movie (idFile, c00, c01, c02, c03, c04, c06, c07, c08, c10, c11, c12, c14, c15, c16, c18, c20, c21, c22, c23, idSet, premiered, originalLanguage)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            primary_file_id, title, summary, summary, tagline, c04_val, writers_str, year,
                            thumb_xml, title, duration_sec, mpaa_cert, genres_str, directors_str, orig_name,
                            studios_str, fanart_xml, countries_str, folder_slash, root_path_str, set_id_val,
                            premiered, orig_lang,
                        ),
                    )
                else:
                    cur.execute(
                        """INSERT INTO movie (idFile, c00, c01, c02, c03, c04, c06, c07, c08, c10, c11, c12, c14, c15, c16, c18, c20, c21, c22, c23, idSet, premiered)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            primary_file_id, title, summary, summary, tagline, c04_val, writers_str, year,
                            thumb_xml, title, duration_sec, mpaa_cert, genres_str, directors_str, orig_name,
                            studios_str, fanart_xml, countries_str, folder_slash, root_path_str, set_id_val,
                            premiered,
                        ),
                    )
                movie_id = int(cur.lastrowid or 0)

            if not movie_id:
                continue

            # ratings
            cur.execute("DELETE FROM rating WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
            rating_id = 0
            for r_item in (item.get("ratings_list") or []):
                r_name = r_item.get("Name") or r_item.get("name") or "themoviedb"
                r_val = float(r_item.get("Value") or r_item.get("value") or 0.0)
                r_votes = int(r_item.get("Votes") or r_item.get("votes") or 0)
                r_def = str(r_item.get("Default") or r_item.get("default") or "")
                cur.execute(
                    "INSERT INTO rating (media_id, media_type, rating_type, rating, votes) VALUES (?, 'movie', ?, ?, ?)",
                    (movie_id, r_name, r_val, r_votes),
                )
                rid = int(cur.lastrowid or 0)
                if rid > 0 and (r_def == "true" or rating_id == 0):
                    rating_id = rid

            # uniqueid
            cur.execute("DELETE FROM uniqueid WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
            unique_id_tmdb = 0
            tmdb_id = int(item.get("tmdb_id") or 0)
            if tmdb_id > 0:
                cur.execute(
                    "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (?, 'movie', ?, 'tmdb')",
                    (movie_id, str(tmdb_id)),
                )
                unique_id_tmdb = int(cur.lastrowid or 0)
            imdb_id = (item.get("imdb_id") or "").strip()
            if imdb_id:
                cur.execute(
                    "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (?, 'movie', ?, 'imdb')",
                    (movie_id, imdb_id),
                )

            cur.execute(
                "UPDATE movie SET c05 = ?, c09 = ? WHERE idMovie = ?",
                (str(rating_id), str(unique_id_tmdb), movie_id),
            )

            # art
            cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
            artworks = item.get("artworks") or {}
            for art_type, art_url in artworks.items():
                if art_url:
                    cur.execute(
                        "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'movie', ?, ?)",
                        (movie_id, art_type, art_url),
                    )

            # videoversion
            if caps["has_videoversion"]:
                vv_item_type = caps["videoversion_item_type"]
                p_ver_name = primary_file.get("version_name") or ""
                p_type_id = 40400
                if p_ver_name and caps["has_videoversiontype"]:
                    p_type_id = _get_or_create_video_version_type_id(cur, p_ver_name, vv_item_type)
                cur.execute(
                    "INSERT OR REPLACE INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (?, ?, 'movie', ?, ?)",
                    (primary_file_id, movie_id, vv_item_type, p_type_id),
                )

                for idx, extra in enumerate(item.get("additional_files") or []):
                    extra_fn = extra.get("file_name") or ""
                    if not extra_fn:
                        continue
                    cur.execute(
                        "SELECT idFile FROM files WHERE idPath = ? AND strFilename = ? LIMIT 1",
                        (movie_path_id, extra_fn),
                    )
                    rf = cur.fetchone()
                    if not rf:
                        cur.execute(
                            "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                            (movie_path_id, extra_fn, now_str),
                        )
                        extra_file_id = int(cur.lastrowid or 0)
                    else:
                        extra_file_id = int(rf[0])

                    if extra_file_id > 0:
                        v_name = extra.get("version_name") or f"版本{idx + 2}"
                        extra_type_id = 40408
                        if caps["has_videoversiontype"]:
                            extra_type_id = _get_or_create_video_version_type_id(cur, v_name, vv_item_type)
                        cur.execute(
                            "INSERT OR REPLACE INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (?, ?, 'movie', ?, ?)",
                            (extra_file_id, movie_id, vv_item_type, extra_type_id),
                        )
                        cur.execute("DELETE FROM movie WHERE idFile = ? AND idMovie <> ?", (extra_file_id, movie_id))
                        if caps["has_streamdetails"]:
                            _inject_stream_details(cur, extra_file_id, extra.get("stream_details"))

            if caps["has_streamdetails"]:
                _inject_stream_details(cur, primary_file_id, primary_file.get("stream_details"))

            # genre
            for g in (item.get("genres") or []):
                g = (g or "").strip()
                if not g:
                    continue
                cur.execute("SELECT genre_id FROM genre WHERE name = ? LIMIT 1", (g,))
                rg = cur.fetchone()
                if not rg:
                    cur.execute("INSERT INTO genre (name) VALUES (?)", (g,))
                    g_id = int(cur.lastrowid or 0)
                else:
                    g_id = int(rg[0])
                if g_id > 0:
                    cur.execute(
                        "INSERT OR IGNORE INTO genre_link (genre_id, media_id, media_type) VALUES (?, ?, 'movie')",
                        (g_id, movie_id),
                    )

            # country & tag
            if caps["has_country"]:
                cur.execute("DELETE FROM country_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                all_countries = []
                for c_name in (item.get("chinese_countries") or []) + (item.get("english_countries") or []):
                    c_name = (c_name or "").strip()
                    if c_name and c_name not in all_countries:
                        all_countries.append(c_name)
                for c_name in all_countries:
                    cur.execute("SELECT country_id FROM country WHERE name = ? LIMIT 1", (c_name,))
                    rc = cur.fetchone()
                    if not rc:
                        cur.execute("INSERT INTO country (name) VALUES (?)", (c_name,))
                        c_id = int(cur.lastrowid or 0)
                    else:
                        c_id = int(rc[0])
                    if c_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO country_link (country_id, media_id, media_type) VALUES (?, ?, 'movie')",
                            (c_id, movie_id),
                        )

            if caps["has_tag"] and item.get("english_countries"):
                cur.execute("DELETE FROM tag_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                for t_name in (item.get("english_countries") or []):
                    t_name = (t_name or "").strip()
                    if not t_name:
                        continue
                    cur.execute("SELECT tag_id FROM tag WHERE name = ? LIMIT 1", (t_name,))
                    rt = cur.fetchone()
                    if not rt:
                        cur.execute("INSERT INTO tag (name) VALUES (?)", (t_name,))
                        t_id = int(cur.lastrowid or 0)
                    else:
                        t_id = int(rt[0])
                    if t_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO tag_link (tag_id, media_id, media_type) VALUES (?, ?, 'movie')",
                            (t_id, movie_id),
                        )

            # studio
            if caps["has_studio"]:
                cur.execute("DELETE FROM studio_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                for s_name in (item.get("studios") or []):
                    s_name = (s_name or "").strip()
                    if not s_name:
                        continue
                    cur.execute("SELECT studio_id FROM studio WHERE name = ? LIMIT 1", (s_name,))
                    rs = cur.fetchone()
                    if not rs:
                        cur.execute("INSERT INTO studio (name) VALUES (?)", (s_name,))
                        s_id = int(cur.lastrowid or 0)
                    else:
                        s_id = int(rs[0])
                    if s_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO studio_link (studio_id, media_id, media_type) VALUES (?, ?, 'movie')",
                            (s_id, movie_id),
                        )

            # actors, directors, writers
            if caps["has_actor"]:
                cur.execute("DELETE FROM director_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                for d_item in (item.get("directors") or []):
                    a_id = _get_or_create_actor_id(cur, True, d_item.get("name"), d_item.get("thumb"))
                    if a_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO director_link (actor_id, media_id, media_type) VALUES (?, ?, 'movie')",
                            (a_id, movie_id),
                        )

                cur.execute("DELETE FROM writer_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                for w_name in (item.get("writers") or []):
                    a_id = _get_or_create_actor_id(cur, True, w_name, "")
                    if a_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO writer_link (actor_id, media_id, media_type) VALUES (?, ?, 'movie')",
                            (a_id, movie_id),
                        )

                cur.execute("DELETE FROM actor_link WHERE media_id = ? AND media_type = 'movie'", (movie_id,))
                for idx, act in enumerate(item.get("actors") or []):
                    a_id = _get_or_create_actor_id(cur, True, act.get("name"), act.get("thumb"))
                    if a_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO actor_link (actor_id, media_id, media_type, role, cast_order) VALUES (?, ?, 'movie', ?, ?)",
                            (a_id, movie_id, act.get("role") or "", idx),
                        )

            success_count += 1

        conn.commit()
        return success_count
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        xbmc.log(f"[RemoteStrmSync] 注入电影至数据库失败 ({db_path}): {e}", xbmc.LOGERROR)
        return 0
    finally:
        conn.close()


def inject_tvshows_to_single_db(db_path, tvshows_sub_dir, items):
    """将远端清单中的电视剧批量直写注入单个 Kodi MyVideos*.db 数据库"""
    if not items or not db_path or not os.path.exists(db_path):
        return 0

    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        cur = conn.cursor()
        caps = _detect_db_capabilities(cur, "tvshow")
        root_slash = to_kodi_slash_path(tvshows_sub_dir, ensure_trailing_slash=True)

        cur.execute("SELECT idPath FROM path WHERE strPath = ? LIMIT 1", (root_slash,))
        row = cur.fetchone()
        if not row:
            cur.execute(
                "INSERT INTO path (strPath, strContent, strScraper, scanRecursive, useFolderNames, noUpdate, exclude) VALUES (?, 'tvshows', 'metadata.tvshows.themoviedb.org.python', 0, 0, 0, 0)",
                (root_slash,),
            )
            root_path_id = int(cur.lastrowid or 0)
        else:
            root_path_id = int(row[0])
            cur.execute(
                "UPDATE path SET strContent = 'tvshows', strScraper = 'metadata.tvshows.themoviedb.org.python', scanRecursive = 0, useFolderNames = 0 WHERE idPath = ?",
                (root_path_id,),
            )

        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        success_count = 0

        for item in items:
            folder_name = item.get("folder_name") or ""
            if not folder_name:
                continue
            show_dir = os.path.join(tvshows_sub_dir, folder_name)
            folder_slash = to_kodi_slash_path(show_dir, ensure_trailing_slash=True)

            cur.execute("SELECT idPath FROM path WHERE strPath = ? LIMIT 1", (folder_slash,))
            r_path = cur.fetchone()
            if not r_path:
                cur.execute(
                    "INSERT INTO path (strPath, strContent, scanRecursive, useFolderNames, noUpdate, exclude, idParentPath) VALUES (?, '', 0, 0, 0, 0, ?)",
                    (folder_slash, root_path_id),
                )
                show_path_id = int(cur.lastrowid or 0)
            else:
                show_path_id = int(r_path[0])
                cur.execute("UPDATE path SET idParentPath = ? WHERE idPath = ?", (root_path_id, show_path_id))

            if not show_path_id:
                continue

            cur.execute("SELECT idShow FROM tvshowlinkpath WHERE idPath = ? LIMIT 1", (show_path_id,))
            r_show = cur.fetchone()
            show_id = int(r_show[0]) if r_show else 0

            clean_title = item.get("clean_title") or item.get("title") or ""
            plot = item.get("plot") or ""
            premiered = item.get("premiered") or item.get("year") or ""
            poster_xml = item.get("poster_xml") or ""
            genres_str = item.get("genres_str") or ""
            fanart_xml = item.get("fanart_xml") or ""
            studio_str = item.get("studio_str") or ""
            orig_name = item.get("original_name") or ""
            duration_sec = int(item.get("duration_seconds") or 0)
            orig_lang = item.get("original_language") or ""

            if show_id > 0:
                if caps["has_original_language"]:
                    cur.execute(
                        """UPDATE tvshow SET c00=?, c01=?, c05=?, c06=?, c08=?, c11=?, c14=?, c16=?, duration=?, originalLanguage=? WHERE idShow=?""",
                        (clean_title, plot, premiered, poster_xml, genres_str, fanart_xml, studio_str, orig_name, duration_sec, orig_lang, show_id),
                    )
                else:
                    cur.execute(
                        """UPDATE tvshow SET c00=?, c01=?, c05=?, c06=?, c08=?, c11=?, c14=?, c16=?, duration=? WHERE idShow=?""",
                        (clean_title, plot, premiered, poster_xml, genres_str, fanart_xml, studio_str, orig_name, duration_sec, show_id),
                    )
            else:
                if caps["has_original_language"]:
                    cur.execute(
                        """INSERT INTO tvshow (c00, c01, c05, c06, c08, c11, c14, c16, duration, originalLanguage) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (clean_title, plot, premiered, poster_xml, genres_str, fanart_xml, studio_str, orig_name, duration_sec, orig_lang),
                    )
                else:
                    cur.execute(
                        """INSERT INTO tvshow (c00, c01, c05, c06, c08, c11, c14, c16, duration) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (clean_title, plot, premiered, poster_xml, genres_str, fanart_xml, studio_str, orig_name, duration_sec),
                    )
                show_id = int(cur.lastrowid or 0)

            if not show_id:
                continue

            cur.execute("INSERT OR IGNORE INTO tvshowlinkpath (idShow, idPath) VALUES (?, ?)", (show_id, show_path_id))

            # rating
            cur.execute("DELETE FROM rating WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
            rating_id = -1
            for r_item in (item.get("ratings_list") or []):
                r_name = r_item.get("Name") or r_item.get("name") or "themoviedb"
                r_val = float(r_item.get("Value") or r_item.get("value") or 0.0)
                r_votes = int(r_item.get("Votes") or r_item.get("votes") or 0)
                r_def = str(r_item.get("Default") or r_item.get("default") or "")
                cur.execute(
                    "INSERT INTO rating (media_id, media_type, rating_type, rating, votes) VALUES (?, 'tvshow', ?, ?, ?)",
                    (show_id, r_name, r_val, r_votes),
                )
                rid = int(cur.lastrowid or 0)
                if rid > 0 and (r_def == "true" or rating_id <= 0):
                    rating_id = rid

            # uniqueid
            cur.execute("DELETE FROM uniqueid WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
            unique_id_tmdb = -1
            tmdb_id = int(item.get("tmdb_id") or 0)
            if tmdb_id > 0:
                cur.execute(
                    "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (?, 'tvshow', ?, 'tmdb')",
                    (show_id, str(tmdb_id)),
                )
                unique_id_tmdb = int(cur.lastrowid or -1)
            imdb_id = (item.get("imdb_id") or "").strip()
            if imdb_id:
                cur.execute(
                    "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (?, 'tvshow', ?, 'imdb')",
                    (show_id, imdb_id),
                )

            c04_val = str(rating_id) if rating_id > 0 else "-1"
            c12_val = str(unique_id_tmdb) if unique_id_tmdb > 0 else ""
            cur.execute("UPDATE tvshow SET c04 = ?, c12 = ? WHERE idShow = ?", (c04_val, c12_val, show_id))

            # art
            cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
            artworks = item.get("artworks") or {}
            for art_type, art_url in artworks.items():
                if art_url:
                    cur.execute(
                        "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'tvshow', ?, ?)",
                        (show_id, art_type, art_url),
                    )

            # genre
            cur.execute("DELETE FROM genre_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
            for g in (item.get("genres") or []):
                g = (g or "").strip()
                if not g:
                    continue
                cur.execute("SELECT genre_id FROM genre WHERE name = ? LIMIT 1", (g,))
                rg = cur.fetchone()
                if not rg:
                    cur.execute("INSERT INTO genre (name) VALUES (?)", (g,))
                    g_id = int(cur.lastrowid or 0)
                else:
                    g_id = int(rg[0])
                if g_id > 0:
                    cur.execute(
                        "INSERT OR IGNORE INTO genre_link (genre_id, media_id, media_type) VALUES (?, ?, 'tvshow')",
                        (g_id, show_id),
                    )

            # studio
            if caps["has_studio"]:
                cur.execute("DELETE FROM studio_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
                for s_name in (item.get("studios") or []):
                    s_name = (s_name or "").strip()
                    if not s_name:
                        continue
                    cur.execute("SELECT studio_id FROM studio WHERE name = ? LIMIT 1", (s_name,))
                    rs = cur.fetchone()
                    if not rs:
                        cur.execute("INSERT INTO studio (name) VALUES (?)", (s_name,))
                        s_id = int(cur.lastrowid or 0)
                    else:
                        s_id = int(rs[0])
                    if s_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO studio_link (studio_id, media_id, media_type) VALUES (?, ?, 'tvshow')",
                            (s_id, show_id),
                        )

            # country & tag
            if caps["has_country"]:
                cur.execute("DELETE FROM country_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
                all_countries = []
                for c_name in (item.get("chinese_countries") or []) + (item.get("english_countries") or []):
                    c_name = (c_name or "").strip()
                    if c_name and c_name not in all_countries:
                        all_countries.append(c_name)
                for c_name in all_countries:
                    cur.execute("SELECT country_id FROM country WHERE name = ? LIMIT 1", (c_name,))
                    rc = cur.fetchone()
                    if not rc:
                        cur.execute("INSERT INTO country (name) VALUES (?)", (c_name,))
                        c_id = int(cur.lastrowid or 0)
                    else:
                        c_id = int(rc[0])
                    if c_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO country_link (country_id, media_id, media_type) VALUES (?, ?, 'tvshow')",
                            (c_id, show_id),
                        )

            if caps["has_tag"] and item.get("english_countries"):
                cur.execute("DELETE FROM tag_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
                for t_name in (item.get("english_countries") or []):
                    t_name = (t_name or "").strip()
                    if not t_name:
                        continue
                    cur.execute("SELECT tag_id FROM tag WHERE name = ? LIMIT 1", (t_name,))
                    rt = cur.fetchone()
                    if not rt:
                        cur.execute("INSERT INTO tag (name) VALUES (?)", (t_name,))
                        t_id = int(cur.lastrowid or 0)
                    else:
                        t_id = int(rt[0])
                    if t_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO tag_link (tag_id, media_id, media_type) VALUES (?, ?, 'tvshow')",
                            (t_id, show_id),
                        )

            # actors & directors
            if caps["has_actor"]:
                cur.execute("DELETE FROM actor_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
                for idx, act in enumerate(item.get("actors") or []):
                    a_id = _get_or_create_actor_id(cur, True, act.get("name"), act.get("thumb"))
                    if a_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO actor_link (actor_id, media_id, media_type, role, cast_order) VALUES (?, ?, 'tvshow', ?, ?)",
                            (a_id, show_id, act.get("role") or "", idx),
                        )

                cur.execute("DELETE FROM director_link WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))
                for d_item in (item.get("directors") or []):
                    a_id = _get_or_create_actor_id(cur, True, d_item.get("name"), d_item.get("thumb"))
                    if a_id > 0:
                        cur.execute(
                            "INSERT OR IGNORE INTO director_link (actor_id, media_id, media_type) VALUES (?, ?, 'tvshow')",
                            (a_id, show_id),
                        )

            # all seasons placeholder (season = -1)
            cur.execute("SELECT idSeason FROM seasons WHERE idShow = ? AND season = -1 LIMIT 1", (show_id,))
            rs_all = cur.fetchone()
            if not rs_all:
                cur.execute("INSERT INTO seasons (idShow, season, name) VALUES (?, -1, '')", (show_id,))
                all_seasons_id = int(cur.lastrowid or 0)
            else:
                all_seasons_id = int(rs_all[0])
            if all_seasons_id > 0 and artworks.get("poster"):
                cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'season'", (all_seasons_id,))
                cur.execute(
                    "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'season', 'poster', ?)",
                    (all_seasons_id, artworks["poster"]),
                )

            # seasons & episodes
            for season in (item.get("seasons") or []):
                s_num = int(season.get("season_number") or 1)
                s_name = season.get("season_name") or f"第 {s_num} 季"
                s_folder = season.get("folder_name") or f"Season {s_num:02d}"
                season_dir = os.path.join(show_dir, s_folder)
                season_slash = to_kodi_slash_path(season_dir, ensure_trailing_slash=True)

                cur.execute("SELECT idPath FROM path WHERE strPath = ? LIMIT 1", (season_slash,))
                rsp = cur.fetchone()
                if not rsp:
                    cur.execute(
                        "INSERT INTO path (strPath, strContent, scanRecursive, useFolderNames, noUpdate, exclude, idParentPath) VALUES (?, '', 0, 0, 0, 0, ?)",
                        (season_slash, show_path_id),
                    )
                    season_path_id = int(cur.lastrowid or 0)
                else:
                    season_path_id = int(rsp[0])
                    cur.execute("UPDATE path SET idParentPath = ? WHERE idPath = ?", (show_path_id, season_path_id))

                cur.execute("SELECT idSeason FROM seasons WHERE idShow = ? AND season = ? LIMIT 1", (show_id, s_num))
                rss = cur.fetchone()
                if not rss:
                    cur.execute("INSERT INTO seasons (idShow, season, name) VALUES (?, ?, ?)", (show_id, s_num, s_name))
                    season_id = int(cur.lastrowid or 0)
                else:
                    season_id = int(rss[0])
                    cur.execute("UPDATE seasons SET name = ? WHERE idSeason = ?", (s_name, season_id))

                s_poster = season.get("poster_url") or artworks.get("poster") or ""
                if season_id > 0 and s_poster:
                    cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'season'", (season_id,))
                    cur.execute(
                        "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'season', 'poster', ?)",
                        (season_id, s_poster),
                    )

                for ep in (season.get("episodes") or []):
                    p_file = ep.get("primary_file") or {}
                    p_fn = p_file.get("file_name") or ""
                    if not p_fn or not season_path_id:
                        continue

                    cur.execute(
                        "SELECT idFile FROM files WHERE idPath = ? AND strFilename = ? LIMIT 1",
                        (season_path_id, p_fn),
                    )
                    ref = cur.fetchone()
                    if not ref:
                        cur.execute(
                            "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                            (season_path_id, p_fn, now_str),
                        )
                        p_file_id = int(cur.lastrowid or 0)
                    else:
                        p_file_id = int(ref[0])

                    if not p_file_id:
                        continue

                    ep_s_num = int(ep.get("season_number") or s_num)
                    ep_e_num = int(ep.get("episode_number") or 1)
                    c12_str = str(ep_s_num)
                    c13_str = str(ep_e_num)
                    c18_path = to_kodi_slash_path(os.path.join(season_dir, p_fn), ensure_trailing_slash=False)
                    c19_str = str(season_path_id)

                    cur.execute("SELECT idEpisode FROM episode WHERE idFile = ? LIMIT 1", (p_file_id,))
                    ree = cur.fetchone()
                    if not ree:
                        cur.execute(
                            "SELECT idEpisode FROM episode WHERE idShow = ? AND c12 = ? AND c13 = ? LIMIT 1",
                            (show_id, c12_str, c13_str),
                        )
                        ree = cur.fetchone()
                    episode_id = int(ree[0]) if ree else 0

                    ep_unique_id = 0
                    if tmdb_id > 0:
                        if episode_id > 0:
                            cur.execute(
                                "SELECT uniqueid_id FROM uniqueid WHERE media_id = ? AND media_type = 'episode' AND type = 'tmdb' LIMIT 1",
                                (episode_id,),
                            )
                            ru = cur.fetchone()
                            if ru:
                                ep_unique_id = int(ru[0])
                        if not ep_unique_id:
                            cur.execute(
                                "INSERT INTO uniqueid (media_id, media_type, value, type) VALUES (?, 'episode', ?, 'tmdb')",
                                (episode_id, str(tmdb_id)),
                            )
                            ep_unique_id = int(cur.lastrowid or 0)

                    c20_str = str(ep_unique_id) if ep_unique_id > 0 else ""
                    ep_title = ep.get("title") or f"第 {ep_e_num} 集"
                    ep_plot = ep.get("plot") or ""
                    ep_aired = ep.get("aired") or ""
                    ep_thumb_xml = ep.get("thumb_xml") or ""

                    if episode_id > 0:
                        cur.execute(
                            """UPDATE episode SET idFile=?, c00=?, c01=?, c05=?, c06=?, c12=?, c13=?, c18=?, c19=?, c20=?, idShow=?, idSeason=? WHERE idEpisode=?""",
                            (
                                p_file_id, ep_title, ep_plot, ep_aired, ep_thumb_xml,
                                c12_str, c13_str, c18_path, c19_str, c20_str, show_id, season_id, episode_id,
                            ),
                        )
                    else:
                        cur.execute(
                            """INSERT INTO episode (idFile, c00, c01, c03, c05, c06, c09, c10, c12, c13, c15, c16, c17, c18, c19, c20, idShow, idSeason)
                            VALUES (?, ?, ?, '-1', ?, ?, '0', '', ?, ?, '-1', '-1', '-1', ?, ?, ?, ?, ?)""",
                            (
                                p_file_id, ep_title, ep_plot, ep_aired, ep_thumb_xml,
                                c12_str, c13_str, c18_path, c19_str, c20_str, show_id, season_id,
                            ),
                        )
                        episode_id = int(cur.lastrowid or 0)
                        if episode_id > 0 and ep_unique_id > 0:
                            cur.execute(
                                "UPDATE uniqueid SET media_id = ? WHERE uniqueid_id = ?",
                                (episode_id, ep_unique_id),
                            )

                    if not episode_id:
                        continue

                    cur.execute(
                        "DELETE FROM episode WHERE idShow = ? AND c12 = ? AND c13 = ? AND idEpisode <> ?",
                        (show_id, c12_str, c13_str, episode_id),
                    )

                    if ep.get("thumb_url"):
                        cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'episode'", (episode_id,))
                        cur.execute(
                            "INSERT INTO art (media_id, media_type, type, url) VALUES (?, 'episode', 'thumb', ?)",
                            (episode_id, ep["thumb_url"]),
                        )

                    if caps["has_streamdetails"]:
                        _inject_stream_details(cur, p_file_id, p_file.get("stream_details"))

                    if caps["has_videoversion"]:
                        vv_item_type = caps["videoversion_item_type"]
                        p_ver_name = p_file.get("version_name") or ""
                        p_type_id = 40400
                        if p_ver_name and caps["has_videoversiontype"]:
                            p_type_id = _get_or_create_video_version_type_id(cur, p_ver_name, vv_item_type)
                        cur.execute(
                            "INSERT OR REPLACE INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (?, ?, 'episode', ?, ?)",
                            (p_file_id, episode_id, vv_item_type, p_type_id),
                        )

                        for idx, extra in enumerate(ep.get("additional_files") or []):
                            extra_fn = extra.get("file_name") or ""
                            if not extra_fn:
                                continue
                            cur.execute(
                                "SELECT idFile FROM files WHERE idPath = ? AND strFilename = ? LIMIT 1",
                                (season_path_id, extra_fn),
                            )
                            rf = cur.fetchone()
                            if not rf:
                                cur.execute(
                                    "INSERT INTO files (idPath, strFilename, dateAdded) VALUES (?, ?, ?)",
                                    (season_path_id, extra_fn, now_str),
                                )
                                extra_file_id = int(cur.lastrowid or 0)
                            else:
                                extra_file_id = int(rf[0])

                            if extra_file_id > 0:
                                v_name = extra.get("version_name") or f"源{idx + 2}"
                                extra_type_id = 40408
                                if caps["has_videoversiontype"]:
                                    extra_type_id = _get_or_create_video_version_type_id(cur, v_name, vv_item_type)
                                cur.execute(
                                    "INSERT OR REPLACE INTO videoversion (idFile, idMedia, media_type, itemType, idType) VALUES (?, ?, 'episode', ?, ?)",
                                    (extra_file_id, episode_id, vv_item_type, extra_type_id),
                                )
                                cur.execute("DELETE FROM episode WHERE idFile = ? AND idEpisode <> ?", (extra_file_id, episode_id))
                                if caps["has_streamdetails"]:
                                    _inject_stream_details(cur, extra_file_id, extra.get("stream_details"))

            success_count += 1

        conn.commit()
        return success_count
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        xbmc.log(f"[RemoteStrmSync] 注入剧集至数据库失败 ({db_path}): {e}", xbmc.LOGERROR)
        return 0
    finally:
        conn.close()


def clean_deleted_kodi_library_entries(db_path, lib_dir):
    """静默清理指定媒体库目录下已在本地磁盘移除的孤儿电影与电视剧数据库记录（不触发 Kodi 弹窗）"""
    if not db_path or not os.path.exists(db_path) or not lib_dir:
        return
    prefix_slash = to_kodi_slash_path(lib_dir, ensure_trailing_slash=True)
    conn = sqlite3.connect(db_path, timeout=15.0)
    try:
        cur = conn.cursor()
        # 1. 检查該分库下的电影记录
        cur.execute("SELECT idMovie, c22 FROM movie WHERE c22 LIKE ?", (prefix_slash + "%",))
        for m_id, folder_path in cur.fetchall():
            if folder_path and not os.path.isdir(folder_path.rstrip("/")):
                cur.execute("DELETE FROM movie WHERE idMovie = ?", (m_id,))
                cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'movie'", (m_id,))
                cur.execute("DELETE FROM rating WHERE media_id = ? AND media_type = 'movie'", (m_id,))
                cur.execute("DELETE FROM uniqueid WHERE media_id = ? AND media_type = 'movie'", (m_id,))
                cur.execute("DELETE FROM genre_link WHERE media_id = ? AND media_type = 'movie'", (m_id,))

        # 2. 检查该分库下的剧集记录
        cur.execute(
            """SELECT tl.idShow, p.strPath FROM tvshowlinkpath tl
            JOIN path p ON tl.idPath = p.idPath
            WHERE p.strPath LIKE ?""",
            (prefix_slash + "%",),
        )
        for show_id, show_path in cur.fetchall():
            if show_path and not os.path.isdir(show_path.rstrip("/")):
                cur.execute("DELETE FROM episode WHERE idShow = ?", (show_id,))
                cur.execute("DELETE FROM seasons WHERE idShow = ?", (show_id,))
                cur.execute("DELETE FROM tvshow WHERE idShow = ?", (show_id,))
                cur.execute("DELETE FROM tvshowlinkpath WHERE idShow = ?", (show_id,))
                cur.execute("DELETE FROM art WHERE media_id = ? AND media_type = 'tvshow'", (show_id,))

        conn.commit()
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        xbmc.log(f"[RemoteStrmSync] 清理孤儿记录失败 ({db_path}): {e}", xbmc.LOGWARNING)
    finally:
        conn.close()


def apply_manifest_to_local(manifest, target_dir="", userdata_dirs=None):
    """
    将单个媒体库的远端 manifest 在本地落盘为 .strm 文件，并批量注入本机 Kodi 数据库
    """
    if not manifest or not isinstance(manifest, dict):
        return {"success": False, "error": "empty manifest"}

    lib_name = manifest.get("library_name") or "默认媒体库"
    poster_mode = int(manifest.get("poster_mode") or 0)
    lib_dir = target_dir.strip() if target_dir and str(target_dir).strip() else get_library_strm_dir(lib_name)

    if userdata_dirs is None:
        userdata_dirs = locate_kodi_userdata_dirs()

    # 若该媒体库已关闭海报墙，执行清理
    if poster_mode <= 0 and not target_dir:
        if os.path.isdir(lib_dir):
            shutil.rmtree(lib_dir, ignore_errors=True)
        for ud in userdata_dirs:
            db_path, _ = find_active_kodi_video_db(os.path.join(ud, "Database"))
            if db_path:
                clean_deleted_kodi_library_entries(db_path, lib_dir)
        return {"success": True, "cleaned": True, "library_dir": lib_dir}

    movies_dir = os.path.join(lib_dir, "Movies")
    tvshows_dir = os.path.join(lib_dir, "TVShows")
    os.makedirs(movies_dir, exist_ok=True)
    os.makedirs(tvshows_dir, exist_ok=True)

    movies = manifest.get("movies") or []
    tvshows = manifest.get("tvshows") or []

    active_movie_folders = set()
    for m in movies:
        fn = m.get("folder_name")
        if not fn:
            continue
        active_movie_folders.add(fn)
        m_dir = os.path.join(movies_dir, fn)
        os.makedirs(m_dir, exist_ok=True)
        for existing in os.listdir(m_dir):
            if existing.lower().endswith(".strm"):
                try:
                    os.remove(os.path.join(m_dir, existing))
                except Exception:
                    pass

        pf = m.get("primary_file") or {}
        if pf.get("file_name") and pf.get("strm_content"):
            with open(os.path.join(m_dir, pf["file_name"]), "w", encoding="utf-8") as f:
                f.write(pf["strm_content"].strip() + "\n")

        for af in (m.get("additional_files") or []):
            if af.get("file_name") and af.get("strm_content"):
                with open(os.path.join(m_dir, af["file_name"]), "w", encoding="utf-8") as f:
                    f.write(af["strm_content"].strip() + "\n")

    # 清理已被删除的电影子目录
    for entry in os.listdir(movies_dir):
        full_p = os.path.join(movies_dir, entry)
        if os.path.isdir(full_p) and entry not in active_movie_folders:
            shutil.rmtree(full_p, ignore_errors=True)

    active_tv_folders = set()
    for tv in tvshows:
        fn = tv.get("folder_name")
        if not fn:
            continue
        active_tv_folders.add(fn)
        s_dir = os.path.join(tvshows_dir, fn)
        os.makedirs(s_dir, exist_ok=True)
        for season in (tv.get("seasons") or []):
            sf_name = season.get("folder_name") or f"Season {int(season.get('season_number') or 1):02d}"
            season_dir = os.path.join(s_dir, sf_name)
            os.makedirs(season_dir, exist_ok=True)
            for existing in os.listdir(season_dir):
                if existing.lower().endswith(".strm"):
                    try:
                        os.remove(os.path.join(season_dir, existing))
                    except Exception:
                        pass
            for ep in (season.get("episodes") or []):
                pf = ep.get("primary_file") or {}
                if pf.get("file_name") and pf.get("strm_content"):
                    with open(os.path.join(season_dir, pf["file_name"]), "w", encoding="utf-8") as f:
                        f.write(pf["strm_content"].strip() + "\n")
                for af in (ep.get("additional_files") or []):
                    if af.get("file_name") and af.get("strm_content"):
                        with open(os.path.join(season_dir, af["file_name"]), "w", encoding="utf-8") as f:
                            f.write(af["strm_content"].strip() + "\n")

    # 清理已被删除的剧集子目录
    for entry in os.listdir(tvshows_dir):
        full_p = os.path.join(tvshows_dir, entry)
        if os.path.isdir(full_p) and entry not in active_tv_folders:
            shutil.rmtree(full_p, ignore_errors=True)

    # 注册视频源并注入所有本地 Kodi 数据库
    auto_register_kodi_video_source(lib_dir, lib_name, userdata_dirs=userdata_dirs)

    injected_movies = 0
    injected_tvshows = 0
    for ud in userdata_dirs:
        db_path, _ = find_active_kodi_video_db(os.path.join(ud, "Database"))
        if not db_path:
            continue
        clean_deleted_kodi_library_entries(db_path, lib_dir)
        if movies:
            injected_movies = inject_movies_to_single_db(db_path, movies_dir, movies)
        if tvshows:
            injected_tvshows = inject_tvshows_to_single_db(db_path, tvshows_dir, tvshows)

    try:
        xbmc.executeJSONRPC('{"jsonrpc":"2.0","method":"GUI.ActivateWindow","id":1}')
    except Exception:
        pass

    return {
        "success": True,
        "library_dir": lib_dir,
        "movies_count": len(movies),
        "tvshows_count": len(tvshows),
        "injected_movies": injected_movies,
        "injected_tvshows": injected_tvshows,
    }


def _load_local_sync_state():
    state_file = os.path.join(get_effective_profile_dir(), "remote_strm_sync_state.json")
    if os.path.exists(state_file):
        try:
            with open(state_file, "r", encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:
            pass
    return {}


def _save_local_sync_state(state):
    state_file = os.path.join(get_effective_profile_dir(), "remote_strm_sync_state.json")
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def sync_remote_library_strm(api_client, library_id, target_dir=""):
    """向远程守护进程拉取指定媒体库的 STRM 清单并在本机落盘写库"""
    res = api_client.get_remote_strm_manifest(library_id=library_id)
    if not res or not res.get("success") or not res.get("manifest"):
        return {"success": False, "error": (res or {}).get("error") or "无法获取远程 STRM 清单"}
    manifest = res["manifest"]
    out = apply_manifest_to_local(manifest, target_dir=target_dir)
    if out.get("success") and not target_dir:
        state = _load_local_sync_state()
        state[str(library_id)] = {
            "library_name": manifest.get("library_name") or "",
            "poster_mode": int(manifest.get("poster_mode") or 0),
            "updated_at": int(manifest.get("updated_at") or 0),
            "movie_count": len(manifest.get("movies") or []) + len(manifest.get("tvshows") or []),
            "synced_at": int(time.time()),
        }
        _save_local_sync_state(state)
    return out


def remove_local_library_strm_by_name(lib_name):
    """在本地清理已关闭海报墙或已删除的私有媒体库 STRM 目录与数据库记录"""
    if not lib_name:
        return
    lib_dir = get_library_strm_dir(lib_name)
    if os.path.isdir(lib_dir):
        shutil.rmtree(lib_dir, ignore_errors=True)
    for ud in locate_kodi_userdata_dirs():
        db_path, _ = find_active_kodi_video_db(os.path.join(ud, "Database"))
        if db_path:
            clean_deleted_kodi_library_entries(db_path, lib_dir)


def sync_all_remote_libraries_if_needed(api_client, force=False):
    """
    供 service.py 在远程连接模式下定期调用：
    对比远端媒体库列表的 (poster_mode, updated_at, movie_count) 与本地同步状态，
    自动在电视本地增量生成/更新 .strm 海报墙并注入本机 Kodi 数据库。
    """
    try:
        libs = api_client.get_private_libraries()
        if not isinstance(libs, list):
            return False

        state = _load_local_sync_state()
        remote_ids = set()
        any_changed = False

        for lib in libs:
            lib_id = str(lib.get("id") or "")
            if not lib_id:
                continue
            remote_ids.add(lib_id)
            lib_name = lib.get("name") or ""
            poster_mode = int(lib.get("poster_mode") or 0)
            updated_at = int(lib.get("updated_at") or 0)
            movie_count = int(lib.get("movie_count") or 0)

            prev = state.get(lib_id) or {}
            if poster_mode <= 0:
                if prev.get("poster_mode", 0) > 0:
                    remove_local_library_strm_by_name(prev.get("library_name") or lib_name)
                    state[lib_id] = {
                        "library_name": lib_name,
                        "poster_mode": 0,
                        "updated_at": updated_at,
                        "movie_count": movie_count,
                        "synced_at": int(time.time()),
                    }
                    any_changed = True
                continue

            lib_dir = get_library_strm_dir(lib_name)
            needs_sync = (
                force
                or not prev
                or prev.get("poster_mode") != poster_mode
                or prev.get("updated_at") != updated_at
                or prev.get("movie_count") != movie_count
                or not os.path.isdir(lib_dir)
            )
            if needs_sync:
                xbmc.log(f"[RemoteStrmSync] 检测到远端媒体库【{lib_name}】发生变更，开始本地 STRM 同步...", xbmc.LOGINFO)
                res = sync_remote_library_strm(api_client, lib_id)
                if res.get("success"):
                    state = _load_local_sync_state()
                    state[lib_id] = {
                        "library_name": lib_name,
                        "poster_mode": poster_mode,
                        "updated_at": updated_at,
                        "movie_count": movie_count,
                        "synced_at": int(time.time()),
                    }
                    any_changed = True

        # 清理已在远端删除的媒体库
        for old_id in list(state.keys()):
            if old_id not in remote_ids:
                old_info = state.pop(old_id, None) or {}
                if old_info.get("library_name"):
                    remove_local_library_strm_by_name(old_info["library_name"])
                    any_changed = True

        if any_changed:
            _save_local_sync_state(state)
        return True
    except Exception as e:
        xbmc.log(f"[RemoteStrmSync] 自动同步远端媒体库异常: {e}", xbmc.LOGWARNING)
        return False
