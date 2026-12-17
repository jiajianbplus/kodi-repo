#!/usr/bin/env python3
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
CloudDrive2 一键更新（Kodi 脚本）

运行方式：RunScript(special://skin/scripts/cd2update.py)

功能：
  1. 启动即检测 GitHub 上 cloud-fs/cloud-fs.github.io 的最新稳定版版本号，
     同时读取本机已安装版本（clouddrive.version 文件 -> clouddrive --version
     -> addon.xml），用于给选择窗口每一项加「当前版本x.x.x-」前缀。
  2. 弹出选择窗口：
     - 更新至当前最新版本-x.x.x
     - 手动输入版本号更新（严格校验 x.x.x 格式）
     - 手动选择升级文件（浏览本地 .tgz，按系统类别校验文件名，不符要求重选）
  3. 按系统类别挑选安装包：
     - CoreELEC ng 核心（COREELEC_ARCH 含 -ng） -> clouddrive-2-linux-armv7
     - CoreELEC no 核心                          -> clouddrive-2-linux-aarch64
     - LibreELEC                                 -> clouddrive-2-linux-x86_64
     注意：不能只看 uname -m，ng 核心本身也是 aarch64，
     必须读 /etc/os-release 的 COREELEC_ARCH / COREELEC_DEVICE。
  4. 下载地址：优先 GitHub 直连
     https://github.com/cloud-fs/cloud-fs.github.io/releases/download/v{版本}/{文件名}
     失败后自动改用 gh-proxy 代理
     https://gh-proxy.org/https://github.com/cloud-fs/cloud-fs.github.io/releases/download/v{版本}/{文件名}
     切换下载源时已下载的分段可继续复用（文件标识一致即可）。
  4b. 下载默认按 HTTP Range 分 8 段并行拉取，绕过单连接限速；某段连接中断
     会从该段内部断点继续，不重下整段。只有完全无 Range 时才全量单连接下载。
  4c. 下载文件缓存在 special://temp/cd2update_downloads：先校验残留的完整包
     （gzip 流式校验），命中则直接复用；未完成的 .part 配合 .meta 中记录的
     分段完成状态实现断点续传，只补未完成的分段，失败也保留进度供下次继续。
     进度条只按已完成分段计算，不会把传输中的字节算成已完成。
  0. 启动后先动态发现目标插件：扫描所有 id 包含 "clouddrive" 的插件，只有其 bin
     目录下同时存在 clouddrive 文件和 wwwroot 文件夹的才是需要更新的插件（兼容
     service.clouddrive2 / service.clouddrive 及其它含 clouddrive 的 id）。
  5. 解压目录每次重建，校验 addon.xml 的 id -> 备份 bin 目录 -> 禁用插件（让运行中的
     服务停止并释放文件）-> 直接覆盖 clouddrive 与 wwwroot -> 重新启用插件（新版本
     立即生效，无需重启 Kodi）-> 同步 clouddrive.version -> 结果窗口 -> 清理解压临时
     目录。原本处于禁用状态的插件保持禁用。手动选择升级文件时跳过下载步骤，其余流程
     与自动更新完全一致。
"""

import json
import os
import re
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.request

import xbmc
import xbmcgui

LOG_TAG = "[cd2update] "
# 默认/首选插件 id。真实 id 在运行时由 discover_target_addon() 动态发现后覆盖，
# 以兼容 service.clouddrive2 / service.clouddrive 及其它含 "clouddrive" 的 id。
DEFAULT_ADDON_ID = "service.clouddrive2"
ADDON_ID = DEFAULT_ADDON_ID
# 已发现的插件真实目录（路径），命中后 addon_dir() 直接返回它。
DISCOVERED_ADDON_PATH = [""]
# 候选 id 关键字（不区分大小写）
ADDON_ID_KEYWORD = "clouddrive"

REPO_API = "https://api.github.com/repos/cloud-fs/cloud-fs.github.io/releases/latest"
REPO_API_PROXY = "https://gh-proxy.org/" + REPO_API
DOWNLOAD_DIRECT_PREFIX = (
    "https://github.com/cloud-fs/cloud-fs.github.io/releases/download/"
)
DOWNLOAD_PROXY_PREFIX = "https://gh-proxy.org/" + DOWNLOAD_DIRECT_PREFIX
# 备用代理：主代理分段停滞/断流时，download_package 可从同一断点继续换源
DOWNLOAD_PROXY_PREFIX_BACKUP = "https://gh-proxy.com/" + DOWNLOAD_DIRECT_PREFIX
PROBE_TIMEOUT = 20
USER_AGENT = "Mozilla/5.0 (X11; Linux) Kodi-CD2Update/1.0"
# 分段并行下载线程数；gh-proxy 单连接限速时提升明显，服务器不支持 Range 会自动回退单线程
# urllib 在 8 并发下会被对端拖成 ~175s（实测 4 并发仅 3s），故降到 4
DOWNLOAD_THREADS = 4
DOWNLOAD_TIMEOUT = 45
DOWNLOAD_MAX_SECONDS = 45 * 60
# 断点续传相关：缓存目录独立保留，解压目录每次重建
DOWNLOAD_CACHE_FOLDER = "cd2update_downloads"
PART_SUFFIX = ".part"
META_SUFFIX = ".meta"
SEGMENT_RETRIES = 3

VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
VERSION_IN_TEXT_RE = re.compile(r"(\d+\.\d+\.\d+)")
TAG_RE = re.compile(r"^v?(\d+\.\d+\.\d+)$")
NG_RE = re.compile(r"(?:^|[-_.])ng(?:[-_.]|$)")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def log(message, level=xbmc.LOGINFO):
    xbmc.log(LOG_TAG + str(message), level)


def xpath(path):
    """兼容新旧 Kodi 的 special:// 路径转换。"""
    try:
        import xbmcvfs
        return xbmcvfs.translatePath(path)
    except (ImportError, AttributeError):
        return xbmc.translatePath(path)


def addon_dir():
    if DISCOVERED_ADDON_PATH[0]:
        return DISCOVERED_ADDON_PATH[0]
    return xpath("special://home/addons/" + ADDON_ID)


def addon_dir_for(addon_id):
    """返回指定 id 的插件目录（用于发现阶段，不依赖全局状态）。"""
    return xpath("special://home/addons/" + addon_id)


def bin_dir():
    return os.path.join(addon_dir(), "bin")


def temp_root():
    return xpath("special://temp/")


def run_cmd(argv, timeout=20):
    proc = None
    try:
        proc = subprocess.Popen(
            argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
        )
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        if proc is not None:
            proc.kill()
            proc.communicate()
        return -1, "命令执行超时"
    except Exception as exc:  # noqa: BLE001
        return -1, str(exc)


def read_file(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except Exception:  # noqa: BLE001
        return ""


def open_url(url, timeout=30, headers=None):
    """打开 URL；证书校验失败时退回不校验，兼容部分精简系统缺 CA 证书。"""
    request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
    if headers:
        request_headers.update(headers)
    request = urllib.request.Request(url, headers=request_headers)
    try:
        return urllib.request.urlopen(request, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        text = str(exc).lower()
        if "ssl" in text or "certificate" in text:
            import ssl
            context = ssl._create_unverified_context()
            log("证书校验失败，改用不校验模式重试")
            return urllib.request.urlopen(request, timeout=timeout, context=context)
        raise


def progress(title):
    dialog = xbmcgui.DialogProgress()
    dialog.create(title, "准备中…")
    return dialog


# ---------------------------------------------------------------------------
# 最新版本检测
# ---------------------------------------------------------------------------
def get_latest_version():
    """返回 (版本号, 错误说明)，只接受非 draft / 非 prerelease 的稳定版。"""
    for url in (REPO_API, REPO_API_PROXY):
        try:
            with open_url(url, timeout=20) as response:
                payload = response.read().decode("utf-8", "replace")
            data = json.loads(payload)
        except Exception as exc:  # noqa: BLE001
            log("获取版本失败 %s: %s" % (url, exc))
            continue

        if data.get("draft") or data.get("prerelease"):
            log("最新 release 为非稳定版，跳过：%s" % data.get("tag_name"))
            continue

        match = TAG_RE.match(str(data.get("tag_name", "")).strip())
        if match:
            log("检测到最新稳定版：%s" % match.group(1))
            return match.group(1), ""

    return "", "无法获取 GitHub 最新稳定版版本号，请检查网络或改用手动输入。"


# ---------------------------------------------------------------------------
# 系统类别检测
# ---------------------------------------------------------------------------
def detect_platform():
    """返回 (显示名称, 架构标识)。"""
    values = {}
    for line in read_file("/etc/os-release").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")

    ident = values.get("ID", "").lower()
    name = values.get("NAME", "").lower()
    arch = (
        values.get("COREELEC_ARCH") or values.get("LIBREELEC_ARCH") or ""
    ).lower()
    device = (values.get("COREELEC_DEVICE") or "").lower()

    if "coreelec" in ident or "coreelec" in name:
        if NG_RE.search(arch) or NG_RE.search(device):
            return "CoreELEC ng", "armv7"
        return "CoreELEC no", "aarch64"

    if "libreelec" in ident or "libreelec" in name:
        return "LibreELEC", "x86_64"

    # 兜底：只在读不到 os-release 时按机器字长推断
    machine = run_cmd(["uname", "-m"])[1].strip().lower()
    if machine.startswith("armv7"):
        return "CoreELEC ng（按架构推断）", "armv7"
    if machine == "x86_64":
        return "LibreELEC（按架构推断）", "x86_64"
    return "CoreELEC no（按架构推断）", "aarch64"


def package_name(arch, version):
    return "clouddrive-2-linux-%s-%s.tgz" % (arch, version)


# ---------------------------------------------------------------------------
# 插件 id 与启用状态（Kodi JSON-RPC）
# ---------------------------------------------------------------------------
def read_addon_id():
    xml = read_file(os.path.join(addon_dir(), "addon.xml"))
    match = re.search(r'<addon\b[^>]*\bid\s*=\s*["\']([^"\']+)["\']', xml)
    return match.group(1) if match else ""


def current_version():
    """读取本机已安装的 clouddrive 版本，读不到返回空串。

    优先级：
      1. clouddrive.version 文件（最快，且不会拉起服务）
      2. clouddrive --version（只读输出；注意 -v / version 会真的启动服务，不能用）
      3. addon.xml 的 version 属性（可能是壳版本，仅作兜底）
    """
    text = read_file(os.path.join(addon_dir(), "clouddrive.version"))
    match = VERSION_IN_TEXT_RE.search(text)
    if match:
        return match.group(1)

    binary = os.path.join(bin_dir(), "clouddrive")
    if os.path.exists(binary):
        ret, output = run_cmd([binary, "--version"], timeout=10)
        match = re.search(
            r"clouddrive\s+version\s+(\d+\.\d+\.\d+)", output or "", re.I
        )
        if match:
            return match.group(1)

    xml = read_file(os.path.join(addon_dir(), "addon.xml"))
    match = re.search(
        r'<addon\b[^>]*\bversion\s*=\s*["\'](\d+\.\d+\.\d+)["\']', xml
    )
    return match.group(1) if match else ""


def rpc(method, params):
    payload = json.dumps(
        {"jsonrpc": "2.0", "method": method, "params": params, "id": 1}
    )
    try:
        return json.loads(xbmc.executeJSONRPC(payload))
    except Exception as exc:  # noqa: BLE001
        return {"error": {"message": str(exc)}}


def set_addon_enabled(enabled):
    """启用/禁用插件并回读确认，失败重试 3 次。

    注意 JSON-RPC 方法名是 Addons.SetAddonEnabled，不是 Addons.SetEnabled，
    后者在本机 Kodi 上直接返回「Method not found」。
    """
    state = None
    last_error = ""
    for attempt in range(3):
        data = rpc(
            "Addons.SetAddonEnabled",
            {"addonid": ADDON_ID, "enabled": enabled},
        )
        if "error" in data:
            last_error = str(data["error"].get("message", "未知错误"))
            log("设置插件状态失败（第 %d 次）：%s" % (attempt + 1, last_error))
        state = addon_enabled()
        if state is enabled:
            return True, ""
        time.sleep(0.5)
    if last_error:
        return False, "设置插件状态失败：%s" % last_error
    return False, "插件状态回读不一致，当前为：%s" % (
        "启用" if state else "禁用" if state is False else "未知"
    )


def addon_enabled():
    """回读插件启用状态；返回 True / False，无法确认返回 None。"""
    data = rpc(
        "Addons.GetAddonDetails",
        {"addonid": ADDON_ID, "properties": ["enabled"]},
    )
    result = data.get("result", {}) if not data.get("error") else {}
    addon = result.get("addon", {})
    if "enabled" in addon:
        return bool(addon["enabled"])
    # 部分 Kodi 版本禁用后会省略 enabled 字段，用 Skin 条件兜底
    try:
        if xbmc.getCondVisibility("System.HasAddon(%s)" % ADDON_ID):
            return bool(
                xbmc.getCondVisibility("System.AddonIsEnabled(%s)" % ADDON_ID)
            )
    except Exception:  # noqa: BLE001
        pass
    return None


# ---------------------------------------------------------------------------
# 目标插件动态发现
# ---------------------------------------------------------------------------
def _id_from_addon_xml(path):
    """从插件目录的 addon.xml 读取 id，读不到用目录名兜底。"""
    xml = read_file(os.path.join(path, "addon.xml"))
    match = re.search(r'<addon\b[^>]*\bid\s*=\s*["\']([^"\']+)["\']', xml)
    return match.group(1) if match else os.path.basename(os.path.normpath(path))


def _has_cd2_payload(path):
    """插件目录 bin 下是否同时存在 clouddrive 文件与 wwwroot 文件夹。"""
    if not path or not os.path.isdir(path):
        return False
    binary = os.path.join(path, "bin", "clouddrive")
    wwwroot = os.path.join(path, "bin", "wwwroot")
    return os.path.isfile(binary) and os.path.isdir(wwwroot)


def _candidate_addons_from_disk():
    """扫描插件安装目录，返回所有 id 含 'clouddrive' 的 (id, path)。"""
    found = []
    seen = set()
    for special in ("special://home/addons/", "special://xbmc/addons/"):
        try:
            root = xpath(special)
        except Exception:  # noqa: BLE001
            continue
        try:
            names = os.listdir(root)
        except Exception as exc:  # noqa: BLE001
            log("扫描插件目录失败 %s：%s" % (root, exc))
            continue
        for name in names:
            path = os.path.join(root, name)
            real = os.path.normpath(path)
            if real in seen or not os.path.isdir(path):
                continue
            seen.add(real)
            addon_id = _id_from_addon_xml(path)
            if addon_id and ADDON_ID_KEYWORD in addon_id.lower():
                found.append((addon_id, path))
    return found


def _candidate_addons_from_rpc():
    """通过 JSON-RPC 枚举已安装插件，补充磁盘扫描可能遗漏的安装位置。"""
    found = []
    data = rpc("Addons.GetAddons", {"properties": ["name"]})
    if data.get("error"):
        return found
    addons = data.get("result", {}).get("addons", []) or []
    for item in addons:
        if not isinstance(item, dict):
            continue
        addon_id = item.get("addonid", "")
        if not addon_id or ADDON_ID_KEYWORD not in addon_id.lower():
            continue
        details = rpc(
            "Addons.GetAddonDetails",
            {"addonid": addon_id, "properties": ["path"]},
        )
        path = ""
        if not details.get("error"):
            path = details.get("result", {}).get("addon", {}).get("path", "")
        if not path:
            path = addon_dir_for(addon_id)
        found.append((addon_id, path))
    return found


def discover_target_addon():
    """发现需要更新的 CloudDrive2 插件，返回 (addon_id, addon_path)。

    规则：
      1. 收集所有 id 含 'clouddrive'（忽略大小写）的插件（磁盘扫描 + JSON-RPC 互补）；
      2. 只保留 bin 目录下同时存在 clouddrive 文件与 wwwroot 文件夹的插件；
      3. 多个命中时按优先级排序（service.clouddrive2 > service.clouddrive > 其它），
         并弹窗让用户确认，避免误改其它插件。

    均不满足时返回 ("", "")。
    """
    candidates = {}
    for addon_id, path in _candidate_addons_from_disk():
        candidates.setdefault(addon_id, path)
    for addon_id, path in _candidate_addons_from_rpc():
        if addon_id not in candidates or not _has_cd2_payload(candidates[addon_id]):
            if _has_cd2_payload(path) or addon_id not in candidates:
                candidates[addon_id] = path

    log("clouddrive 候选插件：%s"
        % ["%s -> %s" % (k, v) for k, v in candidates.items()])

    valid = []
    for addon_id, path in candidates.items():
        if _has_cd2_payload(path):
            valid.append((addon_id, path))
            log("有效 CD2 插件（bin/clouddrive + bin/wwwroot 均存在）：%s" % addon_id)
        else:
            log("跳过候选插件（bin 特征不符）：%s -> %s" % (addon_id, path))

    if not valid:
        return "", ""

    def _rank(item):
        aid = item[0]
        if aid == DEFAULT_ADDON_ID:
            return (0, aid)
        if aid.lower() == "service.clouddrive":
            return (1, aid)
        return (2, aid)

    valid.sort(key=_rank)
    if len(valid) == 1:
        return valid[0]

    labels = ["%s  (%s)" % (aid, path) for aid, path in valid]
    try:
        idx = xbmcgui.Dialog().select(
            "检测到多个 CloudDrive 插件，请选择要更新的插件", labels
        )
    except Exception as exc:  # noqa: BLE001
        log("插件选择窗口异常，改用首选插件：%s" % exc)
        return valid[0]
    if idx < 0 or idx >= len(valid):
        return "", ""
    return valid[idx]


def apply_discovered_addon(addon_id, addon_path):
    """把发现的插件写入全局状态，供 addon_dir()/bin_dir()/RPC 使用。"""
    global ADDON_ID
    ADDON_ID = addon_id
    DISCOVERED_ADDON_PATH[0] = addon_path
    log("目标插件已确定：id=%s，目录=%s" % (addon_id, addon_path))


# ---------------------------------------------------------------------------
# 下载 / 解压 / 文件替换
# ---------------------------------------------------------------------------
PROGRESS_STEP = 50 * 1024  # 进度刷新粒度：50KB


class DownloadProgress:
    """下载进度：只显示已下载字节数（MB，两位小数），按 50KB 粒度刷新。"""

    def __init__(self, dialog, total=0):
        self.dialog = dialog
        self.total = total
        self.last = -PROGRESS_STEP

    def show(self, received, force=False):
        if not force and received - self.last < PROGRESS_STEP:
            return
        self.last = received
        percent = 15
        if self.total:
            percent = 15 + int(45 * min(1.0, float(received) / self.total))
        self.dialog.update(percent, "已下载 %.2f MB" % (received / 1048576.0))


def download_dir():
    """下载缓存目录，跨次运行保留，用于复用完整包与断点续传。"""
    path = os.path.join(temp_root(), DOWNLOAD_CACHE_FOLDER)
    if not os.path.isdir(path):
        os.makedirs(path)
    return path


def _write_meta(path, meta):
    """原子写入分段状态，避免脚本中途退出留下半截 JSON。"""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(meta, handle)
        os.replace(tmp, path)
    except Exception as exc:  # noqa: BLE001
        log("写入下载状态文件失败：%s" % exc)


def _read_meta(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001
        return None


def _verify_archive(path):
    """流式解压校验 gzip 包完整性（含 CRC），比重新下载快得多。"""
    try:
        import gzip
        with gzip.open(path, "rb") as handle:
            while handle.read(1024 * 1024):
                pass
        return True
    except Exception as exc:  # noqa: BLE001
        log("缓存包校验失败：%s" % exc)
        return False


def _probe_download(url):
    """探测总大小与资源标识，返回 (total, identity, 是否支持 Range, 连接错误)。"""
    try:
        with open_url(
            url, timeout=PROBE_TIMEOUT, headers={"Range": "bytes=0-0"}
        ) as response:
            if response.getcode() != 206:
                return 0, {}, False, ""
            match = re.search(r"/(\d+)$", response.headers.get("Content-Range", ""))
            if not match:
                return 0, {}, False, ""
            identity = {
                "total": int(match.group(1)),
                "etag": response.headers.get("ETag", ""),
                "last_modified": response.headers.get("Last-Modified", ""),
            }
            return identity["total"], identity, True, ""
    except Exception as exc:  # noqa: BLE001
        log("下载源探测失败：%s" % exc)
        return 0, {}, False, str(exc)


def _discard_partial(destination):
    """丢弃与当前资源不匹配的残留缓存。"""
    for suffix in (PART_SUFFIX, META_SUFFIX):
        path = destination + suffix
        try:
            if os.path.lexists(path):
                os.remove(path)
        except Exception as exc:  # noqa: BLE001
            log("清理残留文件失败 %s：%s" % (path, exc))


def _make_spans(total, count):
    chunk_size = total // count
    spans = []
    for index in range(count):
        start = index * chunk_size
        end = total - 1 if index == count - 1 else start + chunk_size - 1
        spans.append([start, end])
    return spans


def _download_single(url, destination, dialog):
    """兼容模式：单连接顺序下载，服务器不支持 Range 时使用。"""
    dialog.update(15, "正在连接下载服务器…")
    try:
        with open_url(url, timeout=DOWNLOAD_TIMEOUT) as response, open(
            destination, "wb"
        ) as output:
            total = int(response.headers.get("Content-Length") or 0)
            tracker = DownloadProgress(dialog, total)
            tracker.show(0, force=True)
            done = 0
            while True:
                chunk = response.read(65536)
                if not chunk:
                    break
                output.write(chunk)
                done += len(chunk)
                tracker.show(done)
    except Exception as exc:  # noqa: BLE001
        return False, "下载失败：%s" % exc

    if not os.path.exists(destination) or os.path.getsize(destination) < 100000:
        return False, "下载文件不存在或明显不完整，已中止更新。"
    return True, ""


def _range_worker(url, destination, start, end, state, lock, meta, meta_path, index):
    """下载一个字节区间；连接中断后从段内断点继续，不从头重下整段。"""
    try:
        with open(destination, "r+b") as handle:
            position = start
            stalled = 0
            attempts = 0
            with lock:
                state["progress"][index] = 0
            while position <= end:
                request_from = position
                attempts += 1
                try:
                    with open_url(
                        url,
                        timeout=DOWNLOAD_TIMEOUT,
                        headers={"Range": "bytes=%d-%d" % (position, end)},
                    ) as response:
                        if response.getcode() != 206:
                            raise IOError(
                                "服务器忽略 Range 请求（HTTP %s）" % response.getcode()
                            )
                        handle.seek(position)
                        while position <= end:
                            chunk = response.read(min(65536, end - position + 1))
                            if not chunk:
                                break
                            handle.write(chunk)
                            position += len(chunk)
                            with lock:
                                state["progress"][index] = position - start
                    if position != end + 1:
                        raise IOError(
                            "分段数据不完整，已收到 %d/%d 字节"
                            % (position - start, end - start + 1)
                        )
                except Exception as exc:  # noqa: BLE001
                    if position > request_from:
                        stalled = 0
                        log(
                            "分段 %d-%d 在 %d 处中断，从段内断点继续：%s"
                            % (start, end, position, exc)
                        )
                        continue
                    stalled += 1
                    log("分段 %d-%d 第 %d 次无进展：%s" % (start, end, stalled, exc))
                    if stalled >= SEGMENT_RETRIES or attempts >= SEGMENT_RETRIES * 4:
                        raise IOError("分段 %d-%d 连续无法继续：%s" % (start, end, exc))
                    time.sleep(1)
            with lock:
                meta["done"][index] = True
                meta["updated"] = time.time()
                _write_meta(meta_path, meta)
    except Exception as exc:  # noqa: BLE001
        with lock:
            if not state["error"]:
                state["error"] = str(exc)


def download_package(url, destination, dialog):
    """复用完整缓存 -> 断点续传 -> 分段并行下载 -> 单连接回退。"""
    # 1) 已下载完成的包直接校验复用，连网络都不用碰
    if os.path.exists(destination):
        if _verify_archive(destination):
            log("命中完整下载缓存，跳过下载：%s" % destination)
            dialog.update(15, "已有完整下载包，跳过下载")
            _discard_partial(destination)
            return True, ""
        log("残留文件校验失败，删除后重新下载")
        try:
            os.remove(destination)
        except Exception as exc:  # noqa: BLE001
            log("删除损坏缓存失败：%s" % exc)

    dialog.update(15, "正在检查下载源…")
    total, identity, range_ok, probe_error = _probe_download(url)
    if probe_error:
        return False, "无法连接下载源：%s" % probe_error
    tracker = DownloadProgress(dialog, total)

    def fill_pending():
        """仍有 Range 支持时，用单连接逐个补齐未完成分段，保留已完成部分。"""
        local_state = {"progress": {}, "error": ""}
        local_lock = threading.Lock()
        for index, span in enumerate(spans):
            if meta["done"][index]:
                continue
            _range_worker(
                url, part, span[0], span[1], local_state, local_lock,
                meta, meta_path, index,
            )
            if local_state["error"]:
                return False, local_state["error"]
            done_bytes = sum(
                s[1] - s[0] + 1
                for i, s in enumerate(spans) if meta["done"][i]
            )
            tracker.show(done_bytes)
        return True, ""

    def fallback_single(force_full=False):
        """优先补齐剩余分段；只有无 Range 或缓存损坏时才全量单连接下载。"""
        if range_ok and not force_full:
            log("分段并行失败，改用单连接补齐剩余分段（保留已下载部分）")
            ok, message = fill_pending()
            if (
                ok and os.path.exists(part) and os.path.getsize(part) == total
                and _verify_archive(part)
            ):
                os.replace(part, destination)
                try:
                    os.remove(meta_path)
                except Exception:  # noqa: BLE001
                    pass
                return True, ""
            # 失败时保留 .part / .meta，下次运行可直接续传
            return False, message or "补齐失败，已保留断点供下次继续"
        fallback = destination + ".single"
        ok, message = _download_single(url, fallback, dialog)
        if ok:
            try:
                os.replace(fallback, destination)
            except Exception:  # noqa: BLE001
                shutil.move(fallback, destination)
            _discard_partial(destination)
        return ok, message

    # 2) 不支持 Range：无法续传，直接单连接下载
    if not range_ok or not total or total < 1024 * 1024:
        return fallback_single()

    part = destination + PART_SUFFIX
    meta_path = destination + META_SUFFIX
    count = max(1, min(DOWNLOAD_THREADS, 16))
    spans = _make_spans(total, count)
    meta = _read_meta(meta_path)
    if meta and meta.get("url") and meta.get("url") != url:
        log("下载源已切换，文件标识一致时继续断点续传")
    valid_meta = (
        meta is not None
        and meta.get("total") == total
        and meta.get("etag", "") == identity.get("etag", "")
        and meta.get("last_modified", "") == identity.get("last_modified", "")
        and meta.get("spans") == spans
        and isinstance(meta.get("done"), list)
        and len(meta["done"]) == count
        and os.path.exists(part)
        and os.path.getsize(part) == total
    )

    if valid_meta and all(meta["done"]):
        # 所有分段都标记完成：校验通过就直接转正，校验失败从头来
        if _verify_archive(part):
            dialog.update(15, "续传缓存已完整，正在校验…")
            os.replace(part, destination)
            try:
                os.remove(meta_path)
            except Exception:  # noqa: BLE001
                pass
            log("断点缓存已完整，直接复用")
            return True, ""
        log("续传缓存校验失败，从头下载")
        valid_meta = False

    if not valid_meta:
        # 残留与当前版本/服务器资源不匹配，丢弃并重新预分配
        _discard_partial(destination)
        try:
            with open(part, "wb") as handle:
                handle.truncate(total)
        except Exception as exc:  # noqa: BLE001
            return False, "创建续传文件失败：%s" % exc
        meta = {
            "url": url,
            "total": total,
            "etag": identity.get("etag", ""),
            "last_modified": identity.get("last_modified", ""),
            "spans": spans,
            "done": [False] * count,
            "updated": time.time(),
        }
        _write_meta(meta_path, meta)

    pending = [(i, span) for i, span in enumerate(spans) if not meta["done"][i]]
    base_done = sum(
        span[1] - span[0] + 1
        for i, span in enumerate(spans)
        if meta["done"][i]
    )
    if not pending:
        return fallback_single()

    tracker.show(base_done, force=True)
    log(
        "断点续传：已完成 %d/%d 字节，待下载 %d 段"
        % (base_done, total, len(pending))
    )

    state = {"progress": {}, "error": ""}
    lock = threading.Lock()
    workers = [
        threading.Thread(
            target=_range_worker,
            args=(url, part, start, end, state, lock, meta, meta_path, index),
        )
        for index, (start, end) in pending
    ]
    for worker in workers:
        worker.start()

    deadline = time.time() + DOWNLOAD_MAX_SECONDS
    while any(worker.is_alive() for worker in workers):
        with lock:
            received = min(total, base_done + sum(state["progress"].values()))
            error = state["error"]
        if error:
            break
        if time.time() > deadline:
            with lock:
                state["error"] = "下载超时"
            break
        tracker.show(received)
        time.sleep(0.5)

    for worker in workers:
        worker.join(timeout=30)

    with lock:
        error = state["error"]
    if error:
        log("分段下载失败，保留断点改用单线程：%s" % error)
        return fallback_single()

    if not os.path.exists(part) or os.path.getsize(part) != total:
        return False, "下载文件大小不符（期望 %d 字节），已中止。" % total
    if not _verify_archive(part):
        log("下载包校验失败，丢弃断点改用单线程")
        _discard_partial(destination)
        return fallback_single(force_full=True)

    os.replace(part, destination)
    try:
        os.remove(meta_path)
    except Exception:  # noqa: BLE001
        pass
    log("下载完成并校验通过：%s" % destination)
    return True, ""


def safe_extract(archive, destination):
    with tarfile.open(archive, "r:gz") as tar:
        base = os.path.normpath(destination)
        for member in tar.getmembers():
            target = os.path.normpath(os.path.join(base, member.name))
            if target != base and not target.startswith(base + os.sep):
                raise ValueError("压缩包包含越界路径：%s" % member.name)
        tar.extractall(destination)


def find_payload(root):
    """在解压目录里定位 clouddrive 文件和 wwwroot 文件夹。"""
    binary = folder = ""
    for dirpath, dirnames, filenames in os.walk(root):
        if not binary and "clouddrive" in filenames:
            binary = os.path.join(dirpath, "clouddrive")
        if not folder and "wwwroot" in dirnames:
            folder = os.path.join(dirpath, "wwwroot")
        if binary and folder:
            break
    return binary, folder


def backup_bin():
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = os.path.join(temp_root(), "cd2update_backup_" + stamp)
    index = 1
    while os.path.exists(backup):
        backup = os.path.join(temp_root(), "cd2update_backup_%s_%d" % (stamp, index))
        index += 1
    shutil.copytree(bin_dir(), backup)
    return backup


def restore_bin(backup, enable=True):
    """回滚：恢复原 bin 目录，并按原有状态恢复插件启用情况。"""
    try:
        if os.path.isdir(bin_dir()):
            shutil.rmtree(bin_dir())
        shutil.copytree(backup, bin_dir())
    except Exception as exc:  # noqa: BLE001
        log("回滚文件失败：%s" % exc, xbmc.LOGERROR)
    if enable:
        ok, _ = set_addon_enabled(True)
        log("回滚后重新启用插件：%s" % ok)
    else:
        log("原插件本就处于禁用状态，回滚后保持禁用")


def _stage_payload(source_binary, source_www):
    """原子替换：先写临时文件/目录再改名，绕开运行中二进制的 Text file busy。"""
    target_bin = os.path.join(bin_dir(), "clouddrive")
    target_www = os.path.join(bin_dir(), "wwwroot")
    staged_bin = os.path.join(bin_dir(), "clouddrive.new")
    staged_www = os.path.join(bin_dir(), "wwwroot.new")
    old_www = os.path.join(bin_dir(), "wwwroot.old")
    try:
        shutil.copy2(source_binary, staged_bin)
        os.chmod(staged_bin, 0o755)

        if os.path.isdir(staged_www):
            shutil.rmtree(staged_www)
        shutil.copytree(source_www, staged_www)
        if os.path.isdir(old_www):
            shutil.rmtree(old_www)

        if os.path.isdir(target_www):
            os.rename(target_www, old_www)
        try:
            os.replace(staged_bin, target_bin)
            os.rename(staged_www, target_www)
        except Exception:
            if os.path.isdir(old_www) and not os.path.isdir(target_www):
                os.rename(old_www, target_www)
            raise
        if os.path.isdir(old_www):
            shutil.rmtree(old_www)
    except Exception:
        for path in (staged_bin, staged_www):
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                elif os.path.lexists(path):
                    os.remove(path)
            except Exception:  # noqa: BLE001
                pass
        raise


def _copy_payload(source_binary, source_www):
    """传统直接覆盖方式，仅在插件已禁用、原子替换不可用时使用。"""
    target_binary = os.path.join(bin_dir(), "clouddrive")
    shutil.copy2(source_binary, target_binary)
    os.chmod(target_binary, 0o755)

    target_www = os.path.join(bin_dir(), "wwwroot")
    if os.path.isdir(target_www):
        shutil.rmtree(target_www)
    shutil.copytree(source_www, target_www)


def install_from_archive(archive, platform, dialog, version, source_label):
    """校验 id -> 解压 -> 备份 -> 原子替换 -> 按需启用 -> 结果；最后清理解压目录。"""
    label = platform[0]
    work = os.path.join(temp_root(), "cd2update_work")
    if os.path.isdir(work):
        shutil.rmtree(work)
    os.makedirs(work)
    try:
        # 任何写操作之前先确认 addon.xml 的 id，避免误改其它插件。
        # ADDON_ID 已在 main() 中动态发现（可能是 service.clouddrive2 /
        # service.clouddrive 或其它含 "clouddrive" 的 id），这里再做一次核对。
        found_id = read_addon_id()
        if not found_id or ADDON_ID_KEYWORD not in found_id.lower():
            return False, (
                "插件 id 校验失败：addon.xml 的 id 不含 '%s'（实际为 %s），已中止。"
                % (ADDON_ID_KEYWORD, found_id or "空")
            )
        if DISCOVERED_ADDON_PATH[0] and found_id != ADDON_ID:
            return False, (
                "插件 id 校验失败：期望 %s，实际为 %s，已中止。"
                % (ADDON_ID, found_id or "空")
            )

        try:
            dialog.update(62, "正在解压更新包…")
            safe_extract(archive, work)
            source_binary, source_www = find_payload(work)
            if not source_binary or not source_www:
                return False, "安装包内未找到 clouddrive 文件或 wwwroot 文件夹。"

            dialog.update(70, "正在备份原有文件…")
            backup = backup_bin()

            was_enabled = addon_enabled()
            disabled_by_us = False
            # 先禁用插件让运行中的服务停止并释放文件，再直接覆盖。这样重新启用后
            # 服务会用新二进制启动，新版本立即生效，无需重启 Kodi。
            # was_enabled 为 None（状态未知）时也先禁用，保守处理。
            if was_enabled is not False:
                dialog.update(78, "正在禁用插件…")
                ok, message = set_addon_enabled(False)
                if not ok:
                    return False, "禁用插件失败：%s" % message
                disabled_by_us = True
                time.sleep(2)

            dialog.update(85, "正在写入新版本文件…")
            try:
                _copy_payload(source_binary, source_www)
            except Exception as exc2:  # noqa: BLE001
                # 我们禁用过就恢复启用，原本禁用的保持禁用
                restore_bin(backup, enable=disabled_by_us)
                return False, "写入文件失败，已回滚：%s" % exc2

            # 同步版本标记文件，保证下次打开菜单时“当前版本”显示新版本号
            if VERSION_RE.match(version or ""):
                try:
                    with open(
                        os.path.join(addon_dir(), "clouddrive.version"),
                        "w", encoding="utf-8",
                    ) as handle:
                        handle.write(version + "\n")
                except Exception as exc:  # noqa: BLE001
                    log("写入 clouddrive.version 失败（不影响更新）：%s" % exc)

            if disabled_by_us:
                dialog.update(95, "正在启用插件…")
                ok, message = set_addon_enabled(True)
                if not ok:
                    restore_bin(backup, enable=True)
                    return False, "重新启用插件失败，已回滚：%s" % message
                time.sleep(2)
                if addon_enabled() is False:
                    restore_bin(backup, enable=True)
                    return False, "插件回读状态仍为禁用，已回滚到原版本。"

            dialog.update(100, "更新完成")
            return True, (
                "CloudDrive2 更新成功！\n"
                "系统类别：%s\n"
                "目标版本：%s\n"
                "安装包：%s\n"
                "原文件备份：%s\n"
                "%s"
                % (
                    label,
                    version or "未知（手动选择）",
                    source_label,
                    backup,
                    "新版本已启用，无需重启 Kodi。"
                    if disabled_by_us else "插件原本处于禁用状态，已保持禁用。",
                )
            )
        except Exception as exc:  # noqa: BLE001
            return False, "更新过程出错：%s" % exc
    finally:
        # 无论成功失败都清理解压用的临时文件（下载缓存不在此目录，不受影响）
        try:
            if os.path.isdir(work):
                shutil.rmtree(work)
        except Exception as exc:  # noqa: BLE001
            log("清理解压临时目录失败：%s" % exc)


def do_update(version, platform, dialog):
    """GitHub 直连优先 -> 代理兜底 -> 安装，返回 (是否成功, 结果说明)。"""
    filename = package_name(platform[1], version)
    suffix = "v%s/%s" % (version, filename)
    urls = (
        ("GitHub 直连", DOWNLOAD_DIRECT_PREFIX + suffix),
        ("gh-proxy 代理", DOWNLOAD_PROXY_PREFIX + suffix),
        ("gh-proxy 备用", DOWNLOAD_PROXY_PREFIX_BACKUP + suffix),
    )
    # 下载文件单独缓存，work 目录只用于解压，安装后即清理
    archive = os.path.join(download_dir(), filename)
    message = ""
    for label, url in urls:
        log("尝试下载（%s）：%s" % (label, url))
        ok, message = download_package(url, archive, dialog)
        if ok:
            break
        log("%s 下载失败：%s" % (label, message))
        dialog.update(15, "%s 下载失败，正在切换下载源…" % label)
    else:
        return False, "三个下载源均失败：%s" % message
    return install_from_archive(archive, platform, dialog, version, filename)


# ---------------------------------------------------------------------------
# 交互
# ---------------------------------------------------------------------------
def platform_file_rule(platform):
    """返回 (给用户的规则说明, 用于匹配文件名的规范化关键字)。"""
    arch = platform[1]
    if arch == "armv7":
        return "linux-armv7 或 linux-aarch64", ("linux armv7", "linux aarch64")
    if arch == "aarch64":
        return "linux-aarch64", ("linux aarch64",)
    if arch == "x86_64":
        return "linux-x86_64", ("linux x86 64",)
    return "", ()


def file_matches_platform(path, platform):
    """校验 .tgz 文件名是否匹配当前系统；-、_、空格统一后再比对。"""
    if not path or not path.lower().endswith(".tgz"):
        return False
    name = re.sub(r"[-_.]+", " ", os.path.basename(path).lower())
    name = re.sub(r"\s+", " ", name).strip()
    _, tokens = platform_file_rule(platform)
    return any(token in name for token in tokens)


def choose_tgz_file(platform):
    """循环选择升级包，不符合系统就提示重选；取消返回空串。"""
    dialog = xbmcgui.Dialog()
    rule, _ = platform_file_rule(platform)
    while True:
        try:
            path = dialog.browse(
                type=1,
                heading="请选择升级文件（.tgz）",
                shares="files",
                defaultt="",
                useThumbs=False,
                treatAsFolder=False,
                mask=".tgz",
            )
        except TypeError:
            # 兼容不接受关键字参数的极老 Kodi 版本
            path = dialog.browse(
                1, "请选择升级文件（.tgz）", "files", ".tgz", False, False
            )
        if not path or isinstance(path, list):
            log("用户取消文件选择")
            return ""
        if file_matches_platform(path, platform):
            log("手动选择升级文件：%s" % path)
            return path
        dialog.ok(
            "文件与系统不匹配",
            "当前系统：%s" % platform[0],
            "选择的文件：%s" % os.path.basename(path),
            "文件名需包含 %s，请重新选择。" % rule,
        )


def ask_version():
    """循环输入，直到得到严格的 x.x.x 版本号；取消返回空串。"""
    dialog = xbmcgui.Dialog()
    while True:
        entered = dialog.input(
            "手动输入版本号",
            defaultt="",
            type=xbmcgui.INPUT_ALPHANUM,
        )
        if entered is None or not entered.strip():
            return ""
        version = entered.strip()
        if VERSION_RE.match(version):
            return version
        dialog.ok(
            "版本号格式不正确",
            "您输入的是：%s" % version,
            "请输入 x.x.x 格式，例如 1.2.3（不要带 v 前缀或其它字符）。",
        )


def main():
    log("脚本启动")

    # 动态发现目标插件：兼容 service.clouddrive2 / service.clouddrive 及其它
    # id 含 "clouddrive" 的插件；用 bin/clouddrive + bin/wwwroot 过滤出真正
    # 需要更新的插件。发现结果写入全局状态，后续所有路径/RPC 调用都跟随它。
    target_id, target_path = discover_target_addon()
    if not target_id:
        log("未找到有效的 CloudDrive2 插件，中止更新")
        xbmcgui.Dialog().ok(
            "CloudDrive2 更新",
            "未找到需要更新的 CloudDrive2 插件，已中止。",
            "要求：插件 id 含 'clouddrive'，且其 bin 目录同时包含 "
            "clouddrive 文件与 wwwroot 文件夹。",
        )
        return
    apply_discovered_addon(target_id, target_path)

    scan = progress("CloudDrive2 更新")
    try:
        scan.update(10, "正在检测 GitHub 最新稳定版…")
        latest, error = get_latest_version()
        scan.update(100, "检测完成")
    finally:
        scan.close()

    installed = current_version()
    prefix = "当前版本%s-" % installed if installed else "当前版本未知-"
    options = [
        prefix + (
            ("更新至当前最新版本-%s" % latest) if latest
            else "更新至当前最新版本（检测失败）"
        ),
        prefix + "手动输入版本号更新",
        prefix + "手动选择升级文件",
    ]
    selected = xbmcgui.Dialog().select("CloudDrive2 更新", options)
    if selected == -1:
        log("用户取消，未做任何修改")
        return

    platform = detect_platform()
    selected_file = ""
    if selected == 0:
        if not latest:
            xbmcgui.Dialog().ok(
                "版本检测失败", error, "请改用「手动输入版本号更新」或「手动选择升级文件」。"
            )
            return
        version = latest
    elif selected == 1:
        version = ask_version()
        if not version:
            return
    else:
        selected_file = choose_tgz_file(platform)
        if not selected_file:
            return
        match = VERSION_IN_TEXT_RE.search(os.path.basename(selected_file))
        version = match.group(1) if match else ""
    log(
        "目标平台：%s / %s，版本：%s，手动文件：%s"
        % (platform[0], platform[1], version or "未知", selected_file or "无")
    )

    # 所有说明文字合并为一条消息，按钮只保留“是 / 否”
    selected_line = (
        "安装包：%s\n" % os.path.basename(selected_file) if selected_file else ""
    )
    confirmation = (
        "系统类别：%s\n"
        "当前版本：%s\n"
        "目标版本：%s\n"
        "%s\n"
        "更新期间会临时禁用 CloudDrive2 插件，完成后自动启用。"
        % (
            platform[0],
            installed or "未知",
            version or "未知（从文件名识别）",
            selected_line,
        )
    )
    if not xbmcgui.Dialog().yesno(
        "确认更新",
        confirmation,
        nolabel="否",
        yeslabel="是",
    ):
        log("用户放弃更新")
        return

    dialog = progress("CloudDrive2 更新")
    try:
        if selected_file:
            success, message = install_from_archive(
                selected_file, platform, dialog, version, os.path.basename(selected_file)
            )
        else:
            success, message = do_update(version, platform, dialog)
    finally:
        dialog.close()

    xbmcgui.Dialog().ok("更新成功" if success else "更新失败", message)
    log("更新结果：success=%s" % success)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        import traceback
        detail = traceback.format_exc()
        log("脚本异常：%s\n%s" % (exc, detail), xbmc.LOGERROR)
        try:
            xbmcgui.Dialog().ok("CloudDrive2 更新", "脚本运行出错：", str(exc))
        except Exception:  # noqa: BLE001
            pass
