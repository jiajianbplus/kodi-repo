#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
同步引擎
================================================================
以「源设备 -> 目标设备」同步：
1. 视频库 + 纹理库（版本不同则先转换）
2. 海报缓存 Thumbnails（只复制目标缺失的文件，不覆盖）
3. 播放记录 lastPlayed.json（覆盖）
每台设备处理过程通过进度回调显示：当前文件 + 累计数据量(MB/GB, 2位小数)。
"""
import os
import re
import shutil
import tempfile

from . import transport as T
from . import dbconvert as C
from .credentials import safe_log
from .kodi_compat import log, translate_path, get_local_setting, set_local_setting

USERDATA_REL = "userdata"          # 相对 special://home
DB_DIR = "Database"
THUMB_DIR = "Thumbnails"
LASTPLAYED_REL = "addon_data/skin.confluence.diy/lastPlayed.json"
SHARE = "Userdata"


def human_size(nbytes):
    if nbytes is None:
        nbytes = 0
    mb = nbytes / (1024.0 * 1024.0)
    if mb >= 1024:
        return "%.2f GB" % (mb / 1024.0)
    return "%.2f MB" % mb


def short_device_name(name):
    """缩短设备名称用于菜单显示：CoreELEC -> CE，LibreELEC -> LE"""
    if not name:
        return name
    low = name.lower()
    if "libreelec" in low:
        return "LE"
    if "coreelec" in low:
        return "CE"
    return name


class Device:
    """表示一个设备（本机或远程）及其连接信息"""

    def __init__(self, info, own_ip, resolver, is_local=False, paths=None):
        self.info = info
        self.ip = info["ip"]
        self.name = info.get("name", "Kodi")
        self.own_ip = own_ip
        self.is_local = (self.ip == own_ip) or is_local
        self.resolver = resolver
        self.paths = paths
        self.video_ver = None
        self.texture_ver = None
        self.video_db = None       # 文件名
        self.texture_db = None
        self.mtime = None
        self.hostname = None
        self.remote_control = None     # “允许其他设备控制”(EventServer) 开关 True/False/None
        self._ssh_creds = None
        self._smb_creds = None
        self._channel = None      # 实际使用的文件通道: "smb" / "ssh" / None(未定)
        self._db_meta = None     # {filename: {"size":int, "mtime":datetime}}
        self._http_auth = info.get("http_auth")   # 发现阶段找到的可用 HTTP 凭据
        self._http_checked = bool(self._http_auth)
        self.web_auth_required = info.get("web_auth_required")   # 是否开启 HTTP 验证 True/False/None

    def display(self):
        # 菜单显示名：本机固定显示"本机"，远程设备用简称(CE/LE)，避免过长显示不全
        host = "本机" if self.is_local else short_device_name(self.hostname or self.name)
        mt = self.mtime.strftime("%Y.%m.%d %H:%M") if self.mtime else "更新时间未知"
        return "%s / %s / %s更新" % (host, self.ip, mt)

    def label(self):
        return ("本机" if self.is_local else (self.hostname or self.name))

    # ---- 凭据 ----
    def ssh(self):
        if self._ssh_creds is None:
            self._ssh_creds = self.resolver.resolve(
                "ssh", self.ip, lambda u, p: T.ssh_test(u, p, self.ip))
        return self._ssh_creds

    def smb(self):
        if self._smb_creds is None:
            def test(u, p):
                return T.smb_test(u, p, self.ip, SHARE)
            self._smb_creds = self.resolver.resolve(
                "smb", self.ip, test, reason="SMB 访问 Userdata 共享")
        return self._smb_creds

    # ---- HTTP JSON-RPC 验证（允许通过 HTTP 控制 Kodi）----
    def http_auth(self, allow_prompt=False):
        """静默尝试已存/默认 HTTP 凭据(kodi/kodi)，找到能认证的就缓存返回。
        成功时把 web_auth_required 标记为 True（说明该设备开了验证）。
        allow_prompt=True 时在静默失败后弹窗询问。
        返回 (user, password) 或 None。
        """
        if self.is_local:
            return None
        if self._http_checked and self._http_auth:
            return self._http_auth
        def test(u, p):
            return T.probe_kodi(self.ip, auth=(u, p)) is not None
        auth = self.resolver.resolve_silent("http", self.ip, test)
        if not auth and allow_prompt:
            try:
                auth = self.resolver.resolve(
                    "http", self.ip, test, reason="Kodi Web 服务需要用户验证")
            except Exception:
                auth = None
        if auth:
            self._http_auth = auth
            self.web_auth_required = True
            self._http_checked = True
            log("设备 %s 通过 HTTP 验证访问 JSON-RPC（用户 %s）" %
                (self.ip, auth[0]))
        else:
            self._http_checked = True
        return auth

    # ---- 文件通道（SMB 优先，失败自动降级 SSH/SFTP）----
    def ensure_channel(self, allow_prompt=True):
        """
        选定实际使用的文件通道：先静默试 SMB(已存/默认)，再静默试 SSH；
        都不可用时，若 allow_prompt 则依次弹窗询问 SMB、SSH。
        返回 "smb" / "ssh"；本机返回 "local"；彻底失败返回 None。
        """
        if self.is_local:
            self._channel = "local"
            return "local"
        if self._channel:
            return self._channel

        # 1) 静默 SMB
        r = self.resolver.resolve_silent(
            "smb", self.ip,
            lambda u, p: T.smb_test(u, p, self.ip, SHARE))
        if r:
            self._smb_creds, self._channel = r, "smb"
            log("设备 %s 文件通道=SMB(静默探测成功)" % self.ip)
            return "smb"

        # 2) 静默 SSH
        if T.ssh_available():
            r = self.resolver.resolve_silent(
                "ssh", self.ip, lambda u, p: T.ssh_test(u, p, self.ip))
            if r:
                self._ssh_creds, self._channel = r, "ssh"
                log("设备 %s 文件通道=SSH/SFTP(静默探测成功)" % self.ip)
                return "ssh"

        if not allow_prompt:
            return None

        # 3) 静默都失败：先弹 SMB，失败再弹 SSH
        try:
            self._smb_creds = self.smb()
            self._channel = "smb"
            log("设备 %s 文件通道=SMB" % self.ip)
            return "smb"
        except Exception as e:
            log("设备 %s SMB 不可用(%s)，尝试 SSH/SFTP" % (self.ip, e))
        if T.ssh_available():
            try:
                self._ssh_creds = self.ssh()
                self._channel = "ssh"
                log("设备 %s 文件通道=SSH/SFTP" % self.ip)
                return "ssh"
            except Exception as e:
                log("设备 %s SSH/SFTP 也不可用: %s" % (self.ip, e))
        return None

    def _channel_or_raise(self, allow_prompt=True):
        ch = self.ensure_channel(allow_prompt=allow_prompt)
        if ch is None:
            raise IOError(
                "无法访问设备 %s 的媒体库：SMB 与 SSH/SFTP 均不可用，"
                "请检查网络及该设备的文件共享/SSH 设置。" % self.ip)
        return ch

    def refresh_after_channel(self):
        """
        在真正同步前、凭据已就绪后重新探测一次，纠正探测阶段因无凭据
        而得到的推断值（数据库文件名/版本/更新时间）。
        """
        if self.is_local:
            return
        try:
            self.probe(allow_prompt=False)
        except Exception as e:
            log("设备 %s 重新探测失败(沿用推断信息): %s" % (self.ip, e))

    def _remote_userdata(self):
        """远程设备 userdata 绝对路径（CoreELEC/LibreELEC 通用）。"""
        return "/storage/.kodi/userdata"

    # ---- 设备信息探测 ----
    def probe(self, allow_prompt=True):
        """探测 DB 版本与媒体库更新时间。
        allow_prompt=False 用于探测阶段静默列目录（不弹凭据窗），
        同步前在凭据就绪后再 refresh_after_channel 重新探测。
        """
        log("探测设备 %s (%s)" % (self.ip, self.label()))
        # Kodi 版本
        major = self.info.get("major", 0)
        # 主机名
        if self.is_local:
            self.hostname = _local_hostname()
        else:
            self.hostname = T.read_hostname(self.resolver, self.ip)
        if not self.hostname:
            self.hostname = self.name

        # kodi.log 解析 DB 版本（本机直接读，远程走 SSH）
        log_text = self._read_log()
        v_from_log = t_from_log = None
        if log_text:
            v_from_log, t_from_log = T.parse_running_db_versions(log_text)

        # 列出 Database 目录，确定实际文件名 + mtime
        # 关键：通道失败不能中断探测，否则 video_db/texture_db 停留在 None，
        # 同步时 "Database/" + None 会抛 TypeError。
        try:
            files = self.list_db_files(allow_prompt=allow_prompt)
        except Exception as e:
            log("设备 %s 列数据库目录失败(%s)，版本将用 Kodi 主版本推断" %
                (self.ip, e))
            files = []
        if v_from_log:
            self.video_ver = v_from_log
            expected = "MyVideos%d.db" % v_from_log
            self.video_db = _pick_file(files, expected) or expected
        else:
            self.video_db = _newest(files, "MyVideos")
            self.video_ver = _version_from_name(self.video_db)
        if t_from_log:
            self.texture_ver = t_from_log
            expected_t = "Textures%d.db" % t_from_log
            self.texture_db = _pick_file(files, expected_t) or expected_t
        else:
            self.texture_db = _newest(files, "Textures")
            self.texture_ver = _version_from_name(self.texture_db)

        # 推断兜底
        dv, dt = C.infer_versions_from_kodi(major)
        if not self.video_ver:
            self.video_ver = dv
            self.video_db = self.video_db or ("MyVideos%d.db" % dv)
        if not self.texture_ver:
            self.texture_ver = dt
            self.texture_db = self.texture_db or ("Textures%d.db" % dt)

        # 媒体库更新时间 = 最新 MyVideos*.db 的 mtime
        self.mtime = self._newest_video_mtime(files)
        log("设备 %s: 视频=%s 纹理=%s 时间=%s" %
            (self.ip, self.video_db, self.texture_db,
             self.mtime.strftime("%Y-%m-%d %H:%M") if self.mtime else "未知"))

        # “允许其他设备控制”(EventServer)：远程刷新皮肤依赖它。走 JSON-RPC，零 SSH。
        # 若该设备开启了 HTTP 验证，用已解析的凭据访问。
        try:
            if self.is_local:
                self.remote_control = get_local_setting(T.REMOTE_CONTROL_SETTING)
            else:
                auth = self.http_auth()
                self.remote_control = T.remote_control_status(self.ip, auth=auth)
        except Exception as e:
            log("读取 %s 的“允许其他设备控制”状态失败: %s" % (self.ip, e), "error")
        log("设备 %s: 允许其他设备控制=%s" %
            (self.ip, "开启" if self.remote_control else
             ("关闭" if self.remote_control is False else "未知")))

    def enable_remote_control(self, enabled=True):
        """开关本设备的“允许其他设备控制”(EventServer)，立即生效、无需密码。
        返回是否成功；成功时同步更新 self.remote_control。"""
        try:
            if self.is_local:
                ok = set_local_setting(T.REMOTE_CONTROL_SETTING, bool(enabled))
            else:
                ok = T.set_remote_control(self.ip, bool(enabled),
                                          auth=self.http_auth())
            if ok:
                self.remote_control = bool(enabled)
            return ok
        except Exception as e:
            log("设置 %s 的“允许其他设备控制”失败: %s" % (self.ip, e), "error")
            return False

    def _read_log(self):
        """
        本机直接读 kodi.log 作交叉验证；远程设备不再通过 SSH 读取。
        原因：Kodi 进程内 SSH 密码认证不可靠（SIGCHLD 干扰 pty），且 kodi.log
        不在 SMB 共享中。远程版本号改为从 Database 目录文件名推断
        （MyVideosNNN.db / TexturesNN.db），该信息已由 list_db_files() 通过
        匿名 SMB 取得，完全无需凭据。
        """
        if self.is_local:
            path = translate_path("special://logpath/kodi.log")
            try:
                with open(path, "r", encoding="utf-8", errors="ignore") as f:
                    return f.read()
            except Exception:
                return None
        return None

    def list_db_files(self, allow_prompt=True):
        """返回 Database 目录内的文件名列表，同时缓存每个文件的 size/mtime"""
        if self.is_local:
            p = os.path.join(translate_path("special://userdata"), DB_DIR)
            meta = {}
            try:
                for f in os.listdir(p):
                    fp = os.path.join(p, f)
                    if os.path.isfile(fp):
                        st = os.stat(fp)
                        meta[f] = {"size": st.st_size,
                                   "mtime": _dt_from_ts(st.st_mtime)}
            except Exception:
                pass
            self._db_meta = meta
            return list(meta.keys())
        ch = self._channel_or_raise(allow_prompt=allow_prompt)
        if ch == "smb":
            u, pw = self.smb()
            detail = T.smb_list_detail(self.ip, SHARE, u, pw, DB_DIR)
        else:  # ssh
            u, pw = self.ssh()
            remote = self._remote_userdata() + "/" + DB_DIR
            detail = T.ssh_list_detail(self.ip, u, pw, remote)
        meta = {}
        for d in detail:
            if not d.get("is_dir"):
                meta[d["name"]] = {"size": d.get("size"),
                                   "mtime": d.get("mtime")}
        self._db_meta = meta
        return list(meta.keys())

    def _newest_video_mtime(self, files):
        """从 list_db_files() 缓存的元数据中取最新 MyVideos*.db 的 mtime。"""
        best = None
        meta = self._db_meta or {}
        for f in files:
            n = f.lower()
            if not (n.startswith("myvideos") and n.endswith(".db")):
                continue
            info = meta.get(f) or {}
            mt = info.get("mtime")
            if mt and (best is None or mt > best):
                best = mt
        return best

    # ---- 文件读写 ----
    def fetch_file(self, rel, local_dst):
        """从设备下载文件到本地 local_dst（SMB 优先，失败降级 SSH/SCP）"""
        if self.is_local:
            src = os.path.join(translate_path("special://userdata"), rel)
            shutil.copy2(src, local_dst)
            return os.path.getsize(local_dst)
        ch = self._channel_or_raise()
        if ch == "smb":
            u, pw = self.smb()
            rc, _ = T.smb_get(self.ip, SHARE, u, pw, rel, local_dst)
            if rc == 0 and os.path.exists(local_dst):
                return os.path.getsize(local_dst)
            # 同一通道内传输失败，再尝试另一通道
        su, sp = self.ssh()
        full = self._remote_userdata() + "/" + rel
        rc, err = T.scp_transfer(self.ip, su, sp, full, local_dst, to_remote=False)
        if rc == 0 and os.path.exists(local_dst):
            self._channel = "ssh"
            return os.path.getsize(local_dst)
        raise IOError("下载失败: %s (%s)" % (rel, safe_log(err)))

    def push_file(self, local_src, rel):
        """上传本地文件到设备 rel 路径（覆盖；SMB 优先，失败降级 SSH/SCP）"""
        if self.is_local:
            dst = os.path.join(translate_path("special://userdata"), rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(local_src, dst)
            return os.path.getsize(local_src)
        ch = self._channel_or_raise()
        if ch == "smb":
            u, pw = self.smb()
            rc, _ = T.smb_put(self.ip, SHARE, u, pw, local_src, rel)
            if rc == 0:
                return os.path.getsize(local_src)
        su, sp = self.ssh()
        full = self._remote_userdata() + "/" + rel
        # 确保远程父目录存在（scp 不会自动建目录）
        T.ssh_mkdir(self.ip, su, sp, os.path.dirname(full))
        rc, err = T.scp_transfer(self.ip, su, sp, local_src, full, to_remote=True)
        if rc == 0:
            self._channel = "ssh"
            return os.path.getsize(local_src)
        raise IOError("上传失败: %s (%s)" % (rel, safe_log(err)))

    def list_files_recursive(self, base_rel):
        """列出目录下所有文件（相对路径）及大小"""
        if self.is_local:
            root = os.path.join(translate_path("special://userdata"), base_rel)
            out = {}
            for dp, dn, fn in os.walk(root):
                for f in fn:
                    fp = os.path.join(dp, f)
                    rel = os.path.relpath(fp, root).replace(os.sep, "/")
                    out[rel] = os.path.getsize(fp)
            return out
        ch = self._channel_or_raise()
        if ch == "smb":
            u, pw = self.smb()
            return _smb_walk(self.ip, SHARE, u, pw, base_rel)
        u, pw = self.ssh()
        remote = self._remote_userdata() + "/" + base_rel
        return T.ssh_list_files_recursive(self.ip, u, pw, remote)

    def ensure_dirs(self, rel_dirs):
        if self.is_local:
            for d in rel_dirs:
                os.makedirs(os.path.join(translate_path("special://userdata"), d),
                            exist_ok=True)
            return
        ch = self._channel_or_raise()
        all_levels = set()
        for d in rel_dirs:
            parts = d.replace("\\", "/").strip("/").split("/")
            for i in range(1, len(parts) + 1):
                all_levels.add("/".join(parts[:i]))
        levels = sorted(all_levels, key=lambda x: (x.count("/"), x))
        if ch == "smb":
            u, pw = self.smb()
            for d in levels:
                T.smb_mkdir(self.ip, SHARE, u, pw, d)
        else:
            u, pw = self.ssh()
            for d in levels:
                T.ssh_mkdir(self.ip, u, pw,
                            self._remote_userdata() + "/" + d)

    def file_exists(self, rel):
        if self.is_local:
            return os.path.exists(os.path.join(translate_path("special://userdata"), rel))
        ch = self._channel_or_raise()
        if ch == "smb":
            u, pw = self.smb()
            mt, size = T.smb_stat(self.ip, SHARE, u, pw, rel)
            return mt is not None or size is not None
        u, pw = self.ssh()
        return T.ssh_exists(self.ip, u, pw,
                            self._remote_userdata() + "/" + rel)

    def batch_get(self, rels, tmpdir, progress=None):
        """批量取回多个文件到本地 tmpdir，返回 {rel: 本地路径}。通道自动。

        文件名含空格/引号等时，SMB 的 `get "a" "b"` 也不稳，统一改用
        序号文件名 + 显式映射（调用方负责把返回映射写到目标 rel）。
        """
        ch = self._channel_or_raise()
        local_map = {}
        for i, rel in enumerate(rels):
            local_map[rel] = os.path.join(tmpdir, "%08d.bin" % i)
        if ch == "smb":
            u, pw = self.smb()
            cmds = ['get "%s" "%s"' % (
                rel.replace("/", "\\"), local_map[rel])
                for rel in rels]
            T.smb_batch(self.ip, SHARE, u, pw, cmds, progress=progress)
        else:
            u, pw = self.ssh()
            T.ssh_batch_get(self.ip, u, pw, rels,
                            self._remote_userdata(), tmpdir, progress=progress)
            # ssh 解包保持相对目录结构，建立到实际解包路径的映射
            for rel in rels:
                extracted = os.path.join(tmpdir, rel.replace("/", os.sep))
                if os.path.exists(extracted):
                    local_map[rel] = extracted
        return local_map

    def batch_put(self, local_map, rel_to_local, progress=None):
        """批量上传：rel_to_local={rel: 本地路径}，通道自动。返回成功数。"""
        ch = self._channel_or_raise()
        items = [(rel, rel_to_local[rel]) for rel in rel_to_local]
        if ch == "smb":
            u, pw = self.smb()
            cmds = ['put "%s" "%s"' % (
                local, rel.replace("/", "\\")) for rel, local in items]
            T.smb_batch(self.ip, SHARE, u, pw, cmds, progress=progress)
            return len(items)
        u, pw = self.ssh()
        return T.ssh_batch_put(self.ip, u, pw, items,
                               self._remote_userdata(), progress=progress)


def _dt_from_ts(ts):
    import datetime
    return datetime.datetime.fromtimestamp(ts)


def _version_from_name(name):
    import re
    if not name:
        return None
    m = re.search(r"MyVideos(\d+)\.db", name, re.I)
    if m:
        return int(m.group(1))
    m = re.search(r"Textures(\d+)\.db", name, re.I)
    if m:
        return int(m.group(1))
    return None


def _pick_file(files, name):
    for f in files:
        if f.lower() == name.lower():
            return f
    return None


def _newest(files, prefix):
    cand = [f for f in files if f.lower().startswith(prefix.lower()) and f.lower().endswith(".db")]
    if not cand:
        return None
    # 取版本号最大者
    def ver(f):
        import re
        m = re.search(r"(\d+)", f)
        return int(m.group(1)) if m else 0
    return sorted(cand, key=ver)[-1]


def _local_hostname():
    try:
        with open("/etc/hostname") as f:
            return f.read().strip()
    except Exception:
        return None


def _parse_smb_ls(line):
    """解析 smbclient ls 的一行 -> (name, is_dir, size) 或 None
    格式: '  name     D        0  Sat Nov 14 ...'  / '  name     N|A  1234  ...'
    类型 D=目录；N=普通；A=存档(archive) 都算文件。
    """
    m = re.match(r"^\s*(\S+)\s+([DNA])\s+(\d+)\s+", line)
    if not m:
        return None
    name, typ, size = m.group(1), m.group(2), int(m.group(3))
    if name in (".", ".."):
        return None
    return (name, typ == "D", size)


def _smb_walk(host, share, user, pw, base_rel):
    """递归列出 SMB 目录文件 {rel: size}。按目录遍历（每个目录一次连接）。"""
    result = {}

    def walk(rel, prefix):
        # 一次连接：cd + ls
        p = rel.replace("/", "\\").strip("\\")
        cmds = []
        if p:
            cmds.append('cd "%s"' % p)
        cmds.append("ls")
        rc, out = T.smb_run(host, share, user, pw, cmds)
        if rc != 0 and not out:
            return
        subdirs = []
        for line in out.splitlines():
            parsed = _parse_smb_ls(line)
            if not parsed:
                continue
            name, is_dir, size = parsed
            child = (rel + "/" + name).strip("/")
            if is_dir:
                subdirs.append((child, prefix + name + "/"))
            else:
                result[prefix + name] = size
        for child, child_prefix in subdirs:
            walk(child, child_prefix)

    try:
        walk(base_rel, "")
    except Exception as e:
        log("SMB 目录遍历失败: %s" % e, "error")
    return result


# ---------------------------------------------------------------------------
# 同步执行
# ---------------------------------------------------------------------------
class SyncTask:
    """
    progress 回调: (pct, current_file, total_bytes) -> bool(继续?)
    """

    def __init__(self, src, dst, ui=None, update_kodi_lib=True):
        self.src = src
        self.dst = dst
        self.ui = ui
        self.update_kodi_lib = update_kodi_lib
        self.total_bytes = 0
        self.file_count = 0
        self.errors = []

    def _progress(self, pct, current, cancel_guard=True):
        if self.ui:
            return self.ui.progress_update(
                pct, "%s\n累计 %s" % (current, human_size(self.total_bytes)))
        log("[%3d%%] %s | 累计 %s" % (pct, current, human_size(self.total_bytes)))
        return True

    def run(self):
        """执行完整同步，返回统计 dict"""
        log("同步: %s -> %s" % (self.src.display(), self.dst.display()))

        # 同步前准备：确认两端文件通道可用，并在凭据就绪后重新探测数据库信息。
        # 这一步很关键：探测阶段（搜索设备后）可能还没有凭据，导致
        # video_db/texture_db 为空；若直接进同步，"Database/" + None 会抛
        # TypeError。这里先建立通道（必要时弹一次凭据窗），再重新探测纠正。
        for dev in (self.src, self.dst):
            if dev.is_local:
                continue
            try:
                ch = dev.ensure_channel(allow_prompt=True)
                if ch is None:
                    raise IOError(
                        "无法访问设备 %s：SMB 与 SSH/SFTP 均不可用" % dev.ip)
                dev.refresh_after_channel()
            except Exception as e:
                msg = "设备 %s 连接失败: %s" % (dev.ip, e)
                self.errors.append(msg)
                log(msg, "error")

        # 校验数据库文件名：为空则给出明确、可读的中文错误，而不是底层 TypeError
        for role, dev in (("源", self.src), ("目标", self.dst)):
            for attr, label in (("video_db", "视频库"), ("texture_db", "纹理库")):
                if not getattr(dev, attr, None):
                    msg = ("%s设备 %s 的%s文件名无法确定（媒体库信息读取失败）；"
                           "请确认该设备已开启 SMB 共享或 SSH，并可访问 Userdata。" %
                           (role, dev.ip, label))
                    self.errors.append(msg)
                    log(msg, "error")

        if self.errors:
            # 关键前置条件不满足，跳过后续步骤，避免 None 拼接崩溃
            return {
                "files": 0, "bytes": 0, "bytes_human": human_size(0),
                "errors": self.errors,
            }

        steps = [
            ("视频数据库", self._sync_video_db),
            ("纹理数据库", self._sync_texture_db),
            ("海报缓存", self._sync_thumbnails),
            ("播放记录", self._sync_lastplayed),
        ]
        idx = 0
        for title, fn in steps:
            idx += 1
            try:
                fn(base_pct=int(10 * (idx - 1)), span=10)
            except Exception as e:
                self.errors.append("%s: %s" % (title, e))
                log("%s 失败: %s" % (title, e), "error")
        return {
            "files": self.file_count,
            "bytes": self.total_bytes,
            "bytes_human": human_size(self.total_bytes),
            "errors": self.errors,
        }

    def _sync_video_db(self, base_pct, span):
        if not self.src.video_db or not self.dst.video_db:
            raise RuntimeError("视频库文件名缺失，无法同步（请检查两端媒体库探测）")
        rel = DB_DIR + "/" + self.src.video_db
        tmp = tempfile.mktemp(suffix="_" + self.src.video_db)
        try:
            n = self.src.fetch_file(rel, tmp)
            self.total_bytes += n
            self.file_count += 1
            self._progress(base_pct + 2, "读取 %s" % self.src.video_db)

            src_ver = C.detect_video_version(tmp)
            dst_ver = self.dst.video_ver
            need_convert = (src_ver != dst_ver) or \
                (self.src.video_db != self.dst.video_db)
            final = tmp
            if need_convert and dst_ver:
                out = tempfile.mktemp(suffix="_" + ("MyVideos%d.db" % dst_ver))
                def cb(p, m):
                    self._progress(base_pct + int(6 * p / 100),
                                   "转换视频库 %s->%s: %s" % (src_ver, dst_ver, m))
                C.convert_video(tmp, out, dst_ver, cb)
                final = out
            self._progress(base_pct + 8, "写入视频库 %s" % self.dst.video_db)
            self.dst.push_file(final, DB_DIR + "/" + self.dst.video_db)
        finally:
            for p in (tmp,):
                try:
                    os.remove(p)
                except Exception:
                    pass

    def _sync_texture_db(self, base_pct, span):
        if not self.src.texture_db or not self.dst.texture_db:
            raise RuntimeError("纹理库文件名缺失，无法同步（请检查两端媒体库探测）")
        rel = DB_DIR + "/" + self.src.texture_db
        tmp = tempfile.mktemp(suffix="_" + self.src.texture_db)
        try:
            n = self.src.fetch_file(rel, tmp)
            self.total_bytes += n
            self.file_count += 1
            self._progress(base_pct + 2, "读取 %s" % self.src.texture_db)
            src_ver = C.detect_texture_version(tmp)
            dst_ver = self.dst.texture_ver
            need_convert = (src_ver != dst_ver) or \
                (self.src.texture_db != self.dst.texture_db)
            final = tmp
            if need_convert and dst_ver:
                out = tempfile.mktemp(suffix="_" + ("Textures%d.db" % dst_ver))
                def cb(p, m):
                    self._progress(base_pct + int(6 * p / 100),
                                   "转换纹理库 %s->%s: %s" % (src_ver, dst_ver, m))
                C.convert_texture(tmp, out, dst_ver, cb)
                final = out
            self._progress(base_pct + 8, "写入纹理库 %s" % self.dst.texture_db)
            self.dst.push_file(final, DB_DIR + "/" + self.dst.texture_db)
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass

    def _sync_thumbnails(self, base_pct, span):
        self._progress(base_pct, "扫描海报缓存")
        src_files = self.src.list_files_recursive(THUMB_DIR)
        dst_files = self.dst.list_files_recursive(THUMB_DIR)
        missing = [f for f in src_files if f not in dst_files]
        total = len(missing)
        if not total:
            self._progress(base_pct + span, "海报完成: 无新增")
            return

        # 建立目标目录（去重后批量）
        dirs = sorted(set(os.path.dirname(f) for f in missing if os.path.dirname(f)))
        if dirs:
            self.dst.ensure_dirs([THUMB_DIR + "/" + d for d in dirs])

        tmpdir = tempfile.mkdtemp(prefix="ls_thumbs_")
        try:
            # 阶段1：把源端缺失文件批量取到本地临时目录（通道自动）
            rels = [THUMB_DIR + "/" + f for f in missing]
            if self.src.is_local:
                local_map = {}
                for f, rel in zip(missing, rels):
                    lp = os.path.join(tmpdir, "%08d.bin" % len(local_map))
                    shutil.copy2(os.path.join(
                        translate_path("special://userdata"), THUMB_DIR, f), lp)
                    local_map[rel] = lp
                    self._progress(base_pct + int(span * 0.5 * len(local_map) / total),
                                   "读取海报 %d/%d: %s" % (len(local_map), total, f))
            else:
                local_map = self.src.batch_get(
                    rels, tmpdir,
                    progress=lambda d, t: self._progress(
                        base_pct + int(span * 0.5 * d / t),
                        "批量读取海报 %d/%d" % (d, t)))

            # 阶段2：批量上传到目标（通道自动）
            if self.dst.is_local:
                for rel, lp in local_map.items():
                    dstp = os.path.join(translate_path("special://userdata"),
                                        rel.replace("/", os.sep))
                    os.makedirs(os.path.dirname(dstp), exist_ok=True)
                    shutil.copy2(lp, dstp)
                    self.total_bytes += os.path.getsize(lp)
                    self.file_count += 1
            else:
                self.dst.batch_put(
                    local_map, local_map,
                    progress=lambda d, t: self._progress(
                        base_pct + int(span * (0.5 + 0.5 * d / t)),
                        "写入海报 %d/%d" % (d, t)))
                for lp in local_map.values():
                    self.total_bytes += os.path.getsize(lp)
                    self.file_count += 1
        finally:
            try:
                shutil.rmtree(tmpdir)
            except Exception:
                pass
        self._progress(base_pct + span, "海报完成: 新增 %d 个" % total)

    def _sync_lastplayed(self, base_pct, span):
        self._progress(base_pct, "同步播放记录 lastPlayed.json")
        tmp = tempfile.mktemp(suffix="_lastPlayed.json")
        try:
            try:
                n = self.src.fetch_file(LASTPLAYED_REL, tmp)
            except Exception as e:
                self.errors.append("播放记录读取失败: %s" % e)
                return
            self.dst.push_file(tmp, LASTPLAYED_REL)
            self.total_bytes += n
            self.file_count += 1
        finally:
            try:
                os.remove(tmp)
            except Exception:
                pass
        self._progress(base_pct + span, "播放记录完成")
