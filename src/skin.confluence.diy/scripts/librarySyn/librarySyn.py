#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
librarySyn - 多设备媒体库同步脚本
================================================================
安装：把整个 librarySyn 目录放到 special://skin/scripts/ 下
调用：RunScript(special://skin/scripts/librarySyn/librarySyn.py)

功能：
- 搜索局域网内 Kodi/CoreELEC/LibreELEC 设备（8080/JSON-RPC + NetBIOS 名称发现）
- 二级菜单支持手动输入 IP 添加设备
- 以本机为准同步到其它设备，或以某台设备为准同步到本机及其它设备
- 视频库/纹理库跨版本自动转换，海报缓存增量复制，播放记录同步
- 进度条（当前文件 + 累计数据量），结果通知
- SSH/SMB 凭据默认尝试 + 失败弹窗，默认记住；密码不写日志
"""
import os
import sys
import time

# 确保能 import 同目录下的 lib 包
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from lib import transport as T
from lib import synccore as S
from lib import backup as B
from lib.credentials import CredentialStore, CredentialResolver, safe_log
from lib.kodi_compat import UI, log, translate_path, abort_requested, reload_skin, sleep

HEADING = "媒体库同步"


class App:
    def __init__(self):
        self.ui = UI()
        self.store = CredentialStore(
            paths=self, ui=self.ui, logger=lambda m: log(m))
        self.resolver = CredentialResolver(self.store, logger=lambda m: log(m))
        self.devices = []       # Device 对象列表（含本机）
        self.local = None
        self.own_ip = "192.168.66.176"
        self.rc_declined = set()  # 用户明确拒绝开启“允许其他设备控制”的设备 IP

    def special_path(self, special):
        return translate_path(special)

    # ------------------------------------------------------------------
    def run(self):
        log("librarySyn 启动")
        main_options = [
            "搜索局域网内可同步设备",
            "备份媒体库及播放记录",
            "恢复媒体库及播放记录",
        ]
        while True:
            sel = self.ui.select(HEADING, main_options)
            if sel < 0:
                log("用户取消，退出")
                return
            if sel == 0:
                if not T.smbclient_available() and not T.ssh_available():
                    self.ui.ok(HEADING, "未找到 smbclient 或 ssh 工具，无法同步。")
                    continue
                self.do_search_flow()
                return
            elif sel == 1:
                self.do_backup_menu()
            elif sel == 2:
                self.do_restore_menu()

    # ------------------------------------------------------------------
    def do_search_flow(self):
        """主选项1：搜索设备 -> 二级菜单"""
        self.ui.progress_create(HEADING, "正在搜索局域网内的 Kodi 设备…")
        self.ui.progress_update(0, "初始化扫描…")

        def prog(pct, msg):
            return self.ui.progress_update(pct, msg)

        infos, own_ip = T.discover_devices(progress=prog)
        self.own_ip = own_ip
        self.ui.progress_close()

        if not infos:
            # 一台都没发现也继续：本机仍可加入列表，用户可在二级菜单手动输入 IP
            log("扫描未发现设备，进入二级菜单以便手动输入 IP")
            self.ui.notify(HEADING, "未发现可同步设备，可在菜单中手动输入 IP 地址")
            infos = []

        # 构建 Device 对象
        self.devices = []
        for info in infos:
            dev = S.Device(info, own_ip, self.resolver, paths=self)
            self.devices.append(dev)
        self.local = next((d for d in self.devices if d.is_local), None)
        if self.local is None:
            # 本机不在扫描结果里，补一个
            self.local = S.Device(
                {"ip": own_ip, "name": "Kodi", "major": 0, "minor": 0},
                own_ip, self.resolver, is_local=True, paths=self)
            self.devices.insert(0, self.local)

        # 探测每台设备信息（更新时间）
        self.ui.progress_create(HEADING, "正在读取设备信息…")
        total = len(self.devices)
        for i, d in enumerate(self.devices):
            self.ui.progress_update(int(100 * i / total), "读取 %s" % d.ip)
            try:
                d.probe()
            except Exception as e:
                log("探测 %s 失败: %s" % (d.ip, e), "error")
        self.ui.progress_close()

        # 对开启了 HTTP 用户验证的设备，询问是否自动关闭验证并清空密码
        self.try_disable_web_auth()

        # 检测并确保各设备的“允许其他设备控制”(EventServer)，远程刷新依赖它
        self.check_remote_control()

        self.secondary_menu()

    # ------------------------------------------------------------------
    def try_disable_web_auth(self):
        """扫描/探测后发现带 HTTP 用户验证的设备，提示用户已用凭据正常访问。

        说明：Kodi 不允许通过 JSON-RPC 可靠地关闭自身 Web 验证——实测该操作
        会失败或导致 Web 服务停止监听（需重启 Kodi），且部分版本重启后会把该
        设置重置为默认值。因此脚本不做自动关闭，仅用已保存/默认的 HTTP 凭据
        正常访问，保证发现、探测、同步、远程刷新全部可用。
        若用户希望免密，可自行到该设备的 Kodi「服务→控制」中关闭验证并重启。
        """
        targets = [d for d in self.devices
                   if not d.is_local and d.web_auth_required and d._http_auth]
        if not targets:
            return
        lines = "\n".join("  %s / %s" % (d.label(), d.ip) for d in targets)
        msg = ("以下设备开启了 Kodi Web 服务用户验证：\n%s\n\n"
               "脚本已用 HTTP 凭据正常访问，同步不受影响。\n"
               "如需免密访问，请到对应设备的 Kodi「设置→服务→控制」中\n"
               "关闭“需要身份验证”并重启该设备的 Kodi。"
               % lines)
        self.ui.ok("HTTP 用户验证提示", msg)
        log("检测到 %d 台设备开启 HTTP 验证，已用凭据访问（不自动关闭）" %
            len(targets))

    def check_remote_control(self):
        """检测各设备的“允许其他设备控制”：
        - 本机为关 → 自动开启（不打扰用户）。
        - 远程为关 → 弹窗汇总提示，用户确认后逐个通过 JSON-RPC 免密开启。
        全程走 JSON-RPC，无需 SSH/密码、不弹 SSH 密码框。
        """
        remotes = [d for d in self.devices if d is not self.local]
        off = [d for d in remotes
               if d.remote_control is False and d.ip not in self.rc_declined]

        # 本机：关闭时静默自动开启
        if self.local is not None and self.local.remote_control is False:
            ok = self.local.enable_remote_control(True)
            log("本机“允许其他设备控制”自动开启: %s" % ("成功" if ok else "失败"))

        # 远程：关闭时提示
        if not off:
            return
        lines = "\n".join("  %s / %s" % (d.label(), d.ip) for d in off)
        msg = ("以下设备未开启“允许其他设备控制”(EventServer)：\n%s\n\n"
               "未开启时，同步完成将无法自动刷新其界面。\n"
               "是否自动开启？（通过 Kodi 设置接口，无需密码、立即生效）" % lines)
        if self.ui.yesno("允许其他设备控制", msg, yeslabel="自动开启", nolabel="暂不开启"):
            for d in off:
                ok = d.enable_remote_control(True)
                log("远程 %s 开启“允许其他设备控制”: %s" %
                    (d.ip, "成功" if ok else "失败"))
                if ok:
                    self.ui.notify(HEADING, "%s 已开启“允许其他设备控制”" % d.label())
        else:
            for d in off:
                self.rc_declined.add(d.ip)
            log("用户暂不开启远程设备的“允许其他设备控制”: %s" %
                ", ".join(d.ip for d in off))

    # ------------------------------------------------------------------
    # 备份 / 恢复
    # ------------------------------------------------------------------
    def do_backup_menu(self):
        """主选项2：备份媒体库及播放记录 -> 二级菜单"""
        sel = self.ui.select("备份媒体库及播放记录",
                             ["备份当前媒体库", "备份当前播放记录"])
        if sel < 0:
            return
        if sel == 0:
            self.backup_media_library()
        elif sel == 1:
            self.backup_lastplayed()

    def backup_media_library(self):
        """备份当前媒体库：数据库 + Thumbnails 打包为 tar（带进度条）"""
        dest = self.ui.browse_folder("选择媒体库备份保存路径", B.DEFAULT_BACKUP_DIR)
        if not dest:
            return
        self.ui.progress_create(HEADING, "准备备份媒体库…")
        try:
            r = B.backup_media(dest, progress=self.ui.progress_update)
        except Exception as e:
            self.ui.progress_close()
            log("媒体库备份失败: %s" % e, "error")
            self.ui.ok(HEADING, "媒体库备份失败:\n%s" % e)
            return
        self.ui.progress_close()
        if r.get("canceled"):
            self.ui.notify(HEADING, "已取消媒体库备份")
            return
        self.ui.ok(HEADING, "%s已完成，文件大小为%s。" % (r["name"], B.human_size(r["bytes"])))
        self.ui.notify(HEADING, "媒体库备份完成: %s" % r["name"])

    def backup_lastplayed(self):
        """备份当前播放记录：lastPlayed.json 打包为 tar"""
        dest = self.ui.browse_folder("选择播放记录备份保存路径", B.DEFAULT_BACKUP_DIR)
        if not dest:
            return
        self.ui.progress_create(HEADING, "准备备份播放记录…")
        try:
            r = B.backup_lastplayed(dest, progress=self.ui.progress_update)
        except Exception as e:
            self.ui.progress_close()
            log("播放记录备份失败: %s" % e, "error")
            self.ui.ok(HEADING, "播放记录备份失败:\n%s" % e)
            return
        self.ui.progress_close()
        self.ui.ok(HEADING, "%s已完成。" % r["name"])
        self.ui.notify(HEADING, "播放记录备份完成: %s" % r["name"])

    def do_restore_menu(self):
        """主选项3：恢复媒体库及播放记录 -> 二级菜单"""
        sel = self.ui.select("恢复媒体库及播放记录",
                             ["恢复媒体库备份", "恢复当前播放记录"])
        if sel < 0:
            return
        if sel == 0:
            self.restore_media_library()
        elif sel == 1:
            self.restore_lastplayed()

    def restore_media_library(self):
        """恢复媒体库备份：校验 tar -> 覆盖/转换数据库 -> 清空并还原 Thumbnails"""
        path = self.ui.browse_file("选择媒体库备份文件", B.DEFAULT_BACKUP_DIR, ".tar")
        if not path:
            return
        if not os.path.isfile(path):
            self.ui.ok(HEADING, "选择错误:\n文件不存在:\n%s" % path)
            return
        # 先做一次校验（不弹进度条）， failures 立即提示
        self.ui.progress_create(HEADING, "正在分析备份文件…")
        try:
            info = B.inspect_media_tar(path)
        except Exception as e:
            self.ui.progress_close()
            log("分析媒体库备份失败: %s" % e, "error")
            self.ui.ok(HEADING, "选择错误:\n无法读取该 tar 文件:\n%s" % e)
            return
        if not info["video_name"] or not info["texture_name"]:
            self.ui.progress_close()
            missing = []
            if not info["video_name"]:
                missing.append("MyVideos*.db")
            if not info["texture_name"]:
                missing.append("Textures*.db")
            self.ui.ok(HEADING, "选择错误:\n该 tar 缺少必需的数据库文件:\n%s\n\n请选择正确的媒体库备份文件。" %
                       ", ".join(missing))
            return

        # 二次确认（覆盖本机媒体库属于高风险操作）
        self.ui.progress_close()
        if not self.ui.yesno(HEADING,
                             "即将把本机媒体库恢复为:\n%s\n\n"
                             "本机现有 Thumbnails 将被清空替换，是否继续？" %
                             os.path.basename(path),
                             yeslabel="开始恢复", nolabel="取消"):
            return

        self.ui.progress_create(HEADING, "准备恢复媒体库…")
        try:
            r = B.restore_media(path, progress=self.ui.progress_update)
        except Exception as e:
            self.ui.progress_close()
            log("媒体库恢复失败: %s" % e, "error")
            self.ui.ok(HEADING, "媒体库恢复失败:\n%s" % e)
            return
        self.ui.progress_close()

        # 恢复完成后重载本机皮肤，让新的数据库/海报立即生效（与同步流程一致）
        log("媒体库恢复完成，正在重载本机皮肤…")
        reload_skin()
        sleep(3000)

        self.ui.ok(HEADING,
                   "已将本机媒体库恢复为“%s”，总计处理文件大小为%s。" %
                   (r["name"], B.human_size(r["bytes"])))
        self.ui.notify(HEADING, "媒体库已恢复: %s" % r["name"])

    def restore_lastplayed(self):
        """恢复播放记录备份：校验 tar 内 lastPlayed.json -> 覆盖本机"""
        path = self.ui.browse_file("选择播放记录备份文件", B.DEFAULT_BACKUP_DIR, ".tar")
        if not path:
            return
        if not os.path.isfile(path):
            self.ui.ok(HEADING, "选择错误:\n文件不存在:\n%s" % path)
            return
        self.ui.progress_create(HEADING, "正在分析备份文件…")
        try:
            member = B.inspect_played_tar(path)
        except Exception as e:
            self.ui.progress_close()
            log("分析播放记录备份失败: %s" % e, "error")
            self.ui.ok(HEADING, "选择错误:\n无法读取该 tar 文件:\n%s" % e)
            return
        if member is None:
            self.ui.progress_close()
            self.ui.ok(HEADING, "选择错误:\n该 tar 缺少 lastPlayed.json 文件。\n\n"
                       "请选择正确的播放记录备份文件。")
            return
        self.ui.progress_close()

        self.ui.progress_create(HEADING, "准备恢复播放记录…")
        try:
            r = B.restore_lastplayed(path, progress=self.ui.progress_update)
        except Exception as e:
            self.ui.progress_close()
            log("播放记录恢复失败: %s" % e, "error")
            self.ui.ok(HEADING, "播放记录恢复失败:\n%s" % e)
            return
        self.ui.progress_close()
        self.ui.ok(HEADING, "已将本机播放记录恢复为“%s”。" % r["name"])
        self.ui.notify(HEADING, "播放记录已恢复: %s" % r["name"])

    # ------------------------------------------------------------------
    @staticmethod
    def _valid_ip(text):
        """校验是否为合法 IPv4 地址"""
        if not text or not isinstance(text, str):
            return False
        parts = text.strip().split(".")
        if len(parts) != 4:
            return False
        for p in parts:
            if not p.isdigit():
                return False
            n = int(p)
            if n < 0 or n > 255:
                return False
        return True

    def add_manual_device(self):
        """手动输入 IP 添加设备：校验 -> 探测 -> 加入列表。
        返回 True 表示成功添加了设备（调用方据此刷新菜单）。
        """
        # 使用 Kodi 的 IP 专用输入窗口（四段数字键盘），不是全字符键盘
        ip = (self.ui.input_ip("请输入设备 IP 地址", "0.0.0.0") or "").strip()
        if not ip or ip == "0.0.0.0":  # 取消，或完全没改默认值
            return False
        if not self._valid_ip(ip):
            self.ui.ok(HEADING, "IP 地址格式不正确，请输入形如 192.168.1.58 的地址。")
            return False
        # 已存在则不重复添加（含本机）
        if any(d.ip == ip for d in self.devices):
            self.ui.ok(HEADING, "该设备已在列表中，无需重复添加。")
            return False

        log("手动添加设备: %s" % ip)
        info = {"ip": ip, "name": "手动添加", "major": 0, "minor": 0,
                "source": "manual"}
        dev = S.Device(info, self.own_ip, self.resolver, paths=self)

        self.ui.progress_create(HEADING, "正在探测 %s …" % ip)
        self.ui.progress_update(0, "读取设备信息 %s" % ip)
        try:
            dev.probe()
        except Exception as e:
            log("探测手动设备 %s 失败: %s" % (ip, e), "error")
        self.ui.progress_close()

        # 若该设备 HTTP 端口开放但探测信息全空，可能是开启了 HTTP 用户验证：
        # 弹窗询问凭据，认证成功后重新探测，并询问是否关闭验证。
        if T._port_open(ip, T.JSONRPC_PORT, 1.5):
            auth = dev.http_auth(allow_prompt=True)
            if auth:
                # 认证成功：补探测版本号与远程控制状态
                info = T.probe_kodi(ip, auth=auth)
                if info:
                    dev.info["major"] = info.get("major", 0)
                    dev.info["minor"] = info.get("minor", 0)
                dev.remote_control = T.remote_control_status(ip, auth=auth)
                # 提示已用凭据访问；不自动关闭验证（Kodi 不允许可靠地自动关闭）
                self.ui.ok("HTTP 用户验证提示",
                           "设备 %s 开启了 Kodi Web 服务用户验证。\n"
                           "脚本已用凭据正常访问，同步不受影响。\n"
                           "如需免密，请到该设备 Kodi「设置→服务→控制」中\n"
                           "关闭“需要身份验证”并重启该设备 Kodi。" % dev.label())
                log("手动设备 %s 开启 HTTP 验证，已用凭据访问（不自动关闭）" % ip)

        self.devices.append(dev)
        self.ui.notify(HEADING, "已添加设备 %s（%s）" %
                       (dev.label(), dev.display()))
        log("手动设备已加入: %s / %s" % (dev.label(), dev.display()))

        # 单独检测并按需开启“允许其他设备控制”（不影响已配置的设备）
        if dev.remote_control is False:
            msg = ("设备 %s 未开启“允许其他设备控制”(EventServer)。\n"
                   "未开启时同步完成将无法自动刷新其界面。\n"
                   "是否自动开启？（通过 Kodi 设置接口，无需密码）" % dev.label())
            if self.ui.yesno("允许其他设备控制", msg,
                             yeslabel="自动开启", nolabel="暂不开启"):
                ok = dev.enable_remote_control(True)
                log("手动设备 %s 开启“允许其他设备控制”: %s" %
                    (ip, "成功" if ok else "失败"))
            else:
                self.rc_declined.add(ip)
        return True

    def secondary_menu(self):
        """二级菜单：第一项本机，其余远程设备，最后一项手动输入 IP"""
        while True:
            options = [self.local.display()]
            remotes = [d for d in self.devices if d is not self.local]
            for d in remotes:
                options.append(d.display())
            manual_index = len(options)
            options.append("手动输入 IP 地址")

            sel = self.ui.select("选择同步基准", options)
            if sel < 0:
                log("返回上级/退出")
                return
            if sel == manual_index:
                if self.add_manual_device():
                    continue  # 刷新菜单，让用户选择新加的设备
                continue
            if sel == 0:
                ok = self.ui.yesno(
                    HEADING,
                    "是否以本机为准同步其他设备媒体库和播放记录？\n"
                    "选择“是”则开始同步，选择“否”则返回上一级菜单。")
                if not ok:
                    continue
                self.sync_from_local()
                return
            else:
                src = remotes[sel - 1]
                label = src.display()
                ok = self.ui.yesno(
                    HEADING,
                    "是否以“%s”为准同步本机和其他设备媒体库和播放记录？\n"
                    "选择“是”则开始同步，选择“否”则返回上一级菜单。" % label)
                if not ok:
                    continue
                self.sync_from_remote(src)
                return

    # ------------------------------------------------------------------
    def sync_from_local(self):
        """以本机为准：本机 -> 每台其它设备"""
        targets = [d for d in self.devices if d is not self.local]
        self.run_sync_tasks([(self.local, d) for d in targets])

    def sync_from_remote(self, src):
        """以远程设备为准：远程 -> 本机，然后 本机 -> 其它远程（不含 src）"""
        pairs = [(src, self.local)]
        others = [d for d in self.devices if d is not self.local and d is not src]
        for d in others:
            pairs.append((self.local, d))
        self.run_sync_tasks(pairs)

    # ------------------------------------------------------------------
    def run_sync_tasks(self, pairs):
        total_files = 0
        total_bytes = 0
        all_errors = []
        targets = []          # 成功同步到的目标设备（去重），完成后逐一刷新
        target_ips = set()
        idx = 0
        for src, dst in pairs:
            idx += 1
            title = "同步 %d/%d: %s → %s" % (
                idx, len(pairs), src.label(), dst.label())
            self.ui.progress_create(title, "准备中…")
            task = S.SyncTask(src, dst, ui=self.ui)

            # 用应用层的进度封装Ui（映射 SyncTask 回调）
            class PU:
                def __init__(self, appui):
                    self.appui = appui
                def progress_update(self, pct, message):
                    return self.appui.progress_update(pct, message)
            task.ui = PU(self.ui)

            try:
                stat = task.run()
                total_files += stat["files"]
                total_bytes += stat["bytes"]
                all_errors += ["%s→%s: %s" % (src.label(), dst.label(), e)
                               for e in stat["errors"]]
                # 记录成功写入的目标设备（即使有部分错误也刷新，让已写入数据生效）
                if dst.ip not in target_ips:
                    target_ips.add(dst.ip)
                    targets.append(dst)
            except Exception as e:
                all_errors.append("%s→%s: %s" % (src.label(), dst.label(), e))
                log("同步任务异常: %s" % e, "error")
            finally:
                self.ui.progress_close()
            if abort_requested():
                break

        # ---- 同步完成后刷新所有目标设备的皮肤，使新库立即生效（无需重启）----
        # 先刷新远程设备（EventServer UDP，无密码、不弹窗），再刷新本机；
        # 本机 ReloadSkin 是异步重建窗口的，放最后并等待 3 秒，
        # 否则结果窗口会被本机皮肤重载冲掉。
        any_local_reload = False
        for dst in targets:
            if dst.is_local:
                any_local_reload = True
                continue
            # 刷新前再次确认“允许其他设备控制”已开启（EventServer 未开则 UDP 包无效）。
            # 若之前探测发现为关且用户未拒绝，这里补一次静默开启，避免刷新失效。
            if dst.remote_control is False and dst.ip not in self.rc_declined:
                if dst.enable_remote_control(True):
                    log("刷新前已补开远程 %s 的“允许其他设备控制”" % dst.ip)
            ok = T.reload_skin_remote(dst.ip)
            log("已请求远程 %s 重载皮肤: %s" % (dst.ip, "成功" if ok else "失败"))
        if any_local_reload:
            log("同步完成，正在重载本机皮肤 ReloadSkin …")
            reload_skin()
            sleep(3000)   # 等待本机皮肤重建完成，再弹结果窗口

        msg = "处理文件总数: %d\n数据量总数: %s" % (
            total_files, S.human_size(total_bytes))
        if all_errors:
            msg += "\n\n有 %d 项错误:\n%s" % (
                len(all_errors), "\n".join(all_errors[:8]))
        self.ui.ok(HEADING, msg)
        self.ui.notify(HEADING,
                       "完成: %d 个文件, %s" % (total_files, S.human_size(total_bytes)))
        log("同步完成: files=%d bytes=%d" % (total_files, total_bytes))


def main():
    try:
        App().run()
    except Exception as e:
        log("librarySyn 异常: %s" % e, "error")
        try:
            UI().ok(HEADING, "同步脚本出错:\n%s" % safe_log(str(e)))
        except Exception:
            pass


if __name__ == "__main__":
    main()
