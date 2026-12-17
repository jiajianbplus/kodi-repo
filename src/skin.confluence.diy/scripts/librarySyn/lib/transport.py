#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
传输与发现模块
================================================================
- 设备发现：网段并发扫描 8080 + JSON-RPC 验证
- 设备信息：JSON-RPC 名称/版本、/etc/hostname、kodi.log 的 DB 版本
- 远程 mtime：优先 SMB(allinfo)，回退 SSH stat
- 文件传输：SMB(smbclient) 优先，回退 SSH/SCP
所有认证通过 CredentialResolver 完成，密码不写死、不入日志。
"""
import base64
import datetime
import json
import os
import re
import socket
import struct
import subprocess
import tempfile
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from .credentials import safe_log, HTTP_DEFAULTS
from .kodi_compat import log

JSONRPC_PORT = 8080

# Kodi 系播放器 NetBIOS 主机名关键词（不区分大小写）。
# SMB 局域网里可见、但可能未开启 8080/JSON-RPC 的设备，用这些关键词识别。
KODI_NAME_KEYWORDS = ("cebox", "coreelec", "libreelec", "osmc", "kodi")


# ---------------------------------------------------------------------------
# JSON-RPC
# ---------------------------------------------------------------------------
def jsonrpc(ip, method, params=None, port=JSONRPC_PORT, timeout=3, auth=None):
    """调用 JSON-RPC。auth=(user,password) 时附带 HTTP Basic Auth。"""
    payload = {"jsonrpc": "2.0", "method": method, "id": 1}
    if params is not None:
        payload["params"] = params
    try:
        data = json.dumps(payload).encode("utf-8")
        headers = {"Content-Type": "application/json"}
        if auth:
            user, password = auth
            token = base64.b64encode(
                ("%s:%s" % (user or "", password or "")).encode("utf-8")
            ).decode("ascii")
            headers["Authorization"] = "Basic " + token
        req = urllib.request.Request(
            "http://%s:%d/jsonrpc" % (ip, port), data=data, headers=headers)
        return json.loads(urllib.request.urlopen(req, timeout=timeout).read())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Kodi EventServer (UDP) —— 远程执行 builtin，无需凭据
# ---------------------------------------------------------------------------
EVENT_PORT = 9777  # Kodi EventServer 默认端口（LibreELEC/CoreELEC 默认 9777）

def _eventserver_action_packet(action, action_type=1, uid=0):
    """
    构造 Kodi EventServer 的 ACTION 包（兼容 kodi-send 的 xbmcclient 协议）。
    包 = 32 字节头 + payload；payload = 1 字节 action_type + utf8(action) + \\0。
    action_type=1 表示 EXECBUILTIN（执行 Kodi builtin，如 ReloadSkin）。
    """
    payload = bytes([action_type]) + action.encode("utf-8") + b"\x00"
    header = (b"XBMC" + bytes([2]) + bytes([0]) +
              struct.pack("!H", 10) +          # PT_ACTION
              struct.pack("!I", 1) +           # seq
              struct.pack("!I", 1) +           # maxseq
              struct.pack("!H", len(payload)) +
              struct.pack("!I", uid) +
              b"\x00" * 10)
    return header + payload


def eventserver_send(ip, action, port=EVENT_PORT, repeats=2):
    """通过 Kodi EventServer 向远程设备发送一条 builtin；成功返回 True。"""
    if not ip or not action:
        return False
    packet = _eventserver_action_packet(action)
    ok = False
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        for _ in range(max(1, repeats)):
            try:
                sock.sendto(packet, (ip, port))
                ok = True
            except Exception as e:
                log("EventServer 发送失败 %s: %s" % (ip, e), "error")
            time.sleep(0.2)  # 多包间隔，降低 UDP 丢包概率
    finally:
        sock.close()
    if ok:
        log("EventServer -> %s:%d: %s" % (ip, port, safe_log(action)))
    return ok


def reload_skin_remote(ip, port=EVENT_PORT):
    """让远程 Kodi 重载皮肤（无需重启、无需密码），返回是否发送成功。"""
    return eventserver_send(ip, "ReloadSkin", port=port, repeats=3)


# ---------------------------------------------------------------------------
# “允许其他设备控制”(EventServer) 检测与开关
# ---------------------------------------------------------------------------
REMOTE_CONTROL_SETTING = "services.esenabled"   # Kodi: 允许其他系统上的应用程序控制


def remote_control_status(ip, port=JSONRPC_PORT, timeout=3, auth=None):
    """读取远程设备的“允许其他设备控制”开关。True/False；无法读取返回 None。
    走 JSON-RPC；设备开启 HTTP 验证时需传入 auth。"""
    r = jsonrpc(ip, "Settings.GetSettingValue",
                {"setting": REMOTE_CONTROL_SETTING}, port, timeout, auth=auth)
    try:
        return bool(r["result"]["value"])
    except Exception:
        return None


def set_remote_control(ip, enabled=True, port=JSONRPC_PORT, timeout=3, auth=None):
    """通过 JSON-RPC 开关远程设备的“允许其他设备控制”，立即生效、无需重启。
    设备开启 HTTP 验证时需传入 auth。返回是否设置成功。"""
    r = jsonrpc(ip, "Settings.SetSettingValue",
                {"setting": REMOTE_CONTROL_SETTING, "value": bool(enabled)},
                port, timeout, auth=auth)
    return bool(r and r.get("result") is True)


def probe_kodi(ip, port=JSONRPC_PORT, timeout=0.6, auth=None):
    """返回设备信息 dict 或 None"""
    r = jsonrpc(ip, "Application.GetProperties",
                {"properties": ["name", "version"]}, port, timeout, auth=auth)
    if not r or "result" not in r:
        return None
    res = r["result"]
    ver = res.get("version", {})
    return {
        "ip": ip,
        "port": port,
        "name": res.get("name", "Kodi"),
        "major": ver.get("major", 0),
        "minor": ver.get("minor", 0),
        "version_text": "%s.%s" % (ver.get("major", 0), ver.get("minor", 0)),
    }


# ---------------------------------------------------------------------------
# HTTP Web 服务器验证：探测 / 关闭验证 / 清空密码
# ---------------------------------------------------------------------------
WEB_AUTH_SETTING = "services.webserverauthentication"   # Require authentication
WEB_USER_SETTING = "services.webserverusername"
WEB_PASS_SETTING = "services.webserverpassword"
WEB_SERVER_SETTING = "services.webserver"


def web_auth_enabled(ip, port=JSONRPC_PORT, timeout=3, auth=None):
    """读取远程设备是否开启 HTTP 验证。True/False；无法读取返回 None。"""
    r = jsonrpc(ip, "Settings.GetSettingValue",
                {"setting": WEB_AUTH_SETTING}, port, timeout, auth=auth)
    try:
        return bool(r["result"]["value"])
    except Exception:
        return None


def disable_web_auth(ip, auth=None, port=JSONRPC_PORT, timeout=4):
    """关闭远程 Kodi 的 HTTP 用户验证并清空 Web 服务器密码。

    ⚠ 实测注意事项（Kodi 21/22）：Kodi 不允许通过 JSON-RPC 可靠地关闭自身
    Web 验证——该设置可能返回失败，或导致 webserver 停止监听（需重启 Kodi），
    部分版本重启后还会把 authentication 重置为默认 true。因此主流程不调用本
    函数，仅用 HTTP 凭据访问（见 Device.http_auth）。此函数仅作为实验/备用保留。

    依次执行两条 JSON-RPC 设置：
      1) services.webserverauthentication = False
      2) services.webserverpassword = ''
    必须先用能通过的 auth 认证进去。返回 (ok:bool, detail:str)。
    """
    if not auth:
        return (False, "需要先通过 HTTP 验证才能关闭验证")
    steps = [
        (WEB_AUTH_SETTING, False, "关闭用户验证"),
        (WEB_PASS_SETTING, "", "清空密码"),
    ]
    done = []
    for setting, value, label in steps:
        r = jsonrpc(ip, "Settings.SetSettingValue",
                    {"setting": setting, "value": value}, port, timeout, auth=auth)
        ok = bool(r and r.get("result") is True)
        done.append("%s:%s" % (label, "OK" if ok else "失败"))
        if not ok:
            # 关闭验证这一步若失败，后续清空密码无意义
            return (False, ", ".join(done))
    log("已关闭 %s 的 HTTP 用户验证并清空密码: %s" % (ip, ", ".join(done)))
    return (True, ", ".join(done))


def verify_web_access(ip, port=JSONRPC_PORT, timeout=3):
    """无认证访问 JSON-RPC 是否成功（用于确认验证已关闭、后续免密）。"""
    r = jsonrpc(ip, "Application.GetProperties",
                {"properties": ["name"]}, port, timeout, auth=None)
    return bool(r and "result" in r)


def _port_open(ip, port, timeout):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex((ip, port)) == 0
    except Exception:
        return False
    finally:
        s.close()


def local_subnet():
    """探测本机 IP 与网段 192.168.x.0/24"""
    ip = "192.168.66.176"
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
    except Exception:
        pass
    parts = ip.split(".")
    subnet = ".".join(parts[:3]) if len(parts) == 4 else "192.168.66"
    return ip, subnet


def is_kodi_name(name):
    """判断 NetBIOS 主机名是否属于 Kodi 系播放器（不区分大小写）。
    命中 cebox / coreelec / libreelec / osmc / kodi 任一关键词即为 True。
    """
    low = (name or "").lower()
    return any(kw in low for kw in KODI_NAME_KEYWORDS)


def discover_netbios_hosts(progress=None, timeout=8, workers=32):
    """通过 NetBIOS 名称发现局域网内的 Kodi 系播放器。

    用 `nmblookup "*"` 广播枚举本网段所有响应 NetBIOS 的主机 IP，
    再对每个 IP 做 `nmblookup -A` 反查主机名，筛出名字含
    cebox/coreelec/libreelec/osmc/kodi 的设备（不区分大小写）。

    这能发现 SMB 网络邻居里可见、但未开启 Kodi 8080/JSON-RPC 的设备
    （典型如默认配置的 CoreELEC），弥补纯 8080 扫描的遗漏。
    返回设备信息列表：[{ip, name, major:0, minor:0, source:"netbios"}]
    """
    nb = _which("nmblookup")
    if not nb:
        log("nmblookup 不可用，跳过 NetBIOS 名称发现")
        return []
    # 1) 广播枚举网段内所有 NetBIOS 主机 IP
    try:
        p = subprocess.run([nb, "*"], capture_output=True, timeout=timeout)
        out = (p.stdout.decode("utf-8", "replace") +
               p.stderr.decode("utf-8", "replace"))
    except Exception as e:
        log("nmblookup 广播失败: %s" % safe_log(str(e)))
        return []
    ips = []
    for line in out.splitlines():
        m = re.match(r"^\s*(\d{1,3}(?:\.\d{1,3}){3})\s+\S", line)
        if m and m.group(1) not in ips:
            ips.append(m.group(1))
    if not ips:
        return []

    # 2) 并发反查主机名，筛出 Kodi 系
    found = []
    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(netbios_hostname, ip): ip for ip in ips}
        for fut in as_completed(futs):
            done += 1
            if progress:
                progress(done, len(ips), futs[fut])
            try:
                name = fut.result()
            except Exception:
                name = None
            if name and is_kodi_name(name):
                found.append({
                    "ip": futs[fut],
                    "name": name,
                    "major": 0,
                    "minor": 0,
                    "source": "netbios",
                })
    found.sort(key=lambda d: [int(x) for x in d["ip"].split(".")])
    return found


def discover_devices(progress=None, timeout=0.5, workers=64, extra_hosts=None):
    """
    综合发现 Kodi 系设备，progress(pct, msg) 可选：
      1) 扫描本网段开放 8080 的主机，用 JSON-RPC 验证（能拿到版本号）；
      2) 通过 NetBIOS 名称发现 SMB 局域网里的 cebox/coreelec/libreelec 等设备
         （覆盖未开启 8080 的设备）。
    两台方式按 IP 去重：8080 结果优先（含版本信息）。
    返回 (设备信息列表, own_ip)。
    """
    own_ip, subnet = local_subnet()
    hosts = ["%s.%d" % (subnet, i) for i in range(1, 255)]
    for h in (extra_hosts or []):
        if h not in hosts:
            hosts.append(h)
    total = len(hosts)
    found = []

    def worker(ip):
        if not _port_open(ip, JSONRPC_PORT, timeout):
            return None
        # 先无认证尝试
        r = probe_kodi(ip)
        if r:
            r["web_auth_required"] = False
            return r
        # 无认证失败：设备可能开启了 HTTP 用户验证，用默认凭据静默重试
        for user, password in HTTP_DEFAULTS:
            r = probe_kodi(ip, auth=(user, password))
            if r:
                r["web_auth_required"] = True
                r["http_auth"] = (user, password)
                return r
        # 端口开着但两种认证都失败：仍返回一个占位设备，
        # 让用户在二级菜单里通过“手动输入 IP”+ 凭据弹窗处理。
        return {"ip": ip, "name": "需HTTP验证", "major": 0, "minor": 0,
                "web_auth_required": True, "source": "auth_required"}

    done = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(worker, h): h for h in hosts}
        for fut in as_completed(futs):
            done += 1
            if progress:
                progress(int(70 * done / total),
                         "扫描 %s (%d/%d)" % (futs[fut], done, total))
            try:
                r = fut.result()
                if r:
                    r["source"] = "jsonrpc"
                    found.append(r)
            except Exception:
                pass

    # NetBIOS 名称发现：补上未开 8080 的 Kodi 系播放器
    seen_ips = set(d["ip"] for d in found)

    def nb_progress(cur, tot, ip):
        if progress:
            progress(70 + int(25 * cur / max(tot, 1)),
                     "NetBIOS 名称发现 %s (%d/%d)" % (ip, cur, tot))

    try:
        nb_found = discover_netbios_hosts(progress=nb_progress)
    except Exception as e:
        log("NetBIOS 发现失败: %s" % safe_log(str(e)))
        nb_found = []
    for d in nb_found:
        if d["ip"] in seen_ips:
            continue
        # 同名设备若 8080 已发现，用其版本号补全（一般不会走到，因已按 IP 去重）
        found.append(d)
        seen_ips.add(d["ip"])

    found.sort(key=lambda d: [int(x) for x in d["ip"].split(".")])
    if progress:
        progress(100, "发现 %d 台设备" % len(found))
    return found, own_ip


# ---------------------------------------------------------------------------
# 远程主机命令执行（SSH，密码由 resolver 提供；用 ssh 的 BatchMode + stdin 密码）
# ---------------------------------------------------------------------------
def _which(cmd):
    try:
        return subprocess.check_output(["which", cmd], stderr=subprocess.STDOUT,
                                       text=True, timeout=5).strip()
    except Exception:
        return None


def ssh_available():
    return bool(_which("ssh") and _which("scp"))


def smbclient_available():
    return bool(_which("smbclient"))


def ssh_exec(host, user, password, remote_cmd, timeout=30):
    """
    通过 ssh 执行命令。使用 sshpass 若可用，否则用 pty 喂密码。
    返回 (rc, stdout, stderr)。绝不记录密码。
    """
    cmd = ["ssh", "-o", "StrictHostKeyChecking=no",
           "-o", "UserKnownHostsFile=/dev/null",
           "-o", "LogLevel=ERROR",
           "-o", "ConnectTimeout=8",
           "-o", "NumberOfPasswordPrompts=1",
           "-o", "PreferredAuthentications=password,keyboard-interactive,publickey",
           "%s@%s" % (user, host), remote_cmd]
    sshpass = _which("sshpass")
    try:
        if sshpass and password:
            full = [sshpass, "-p", password] + cmd
            p = subprocess.run(full, capture_output=True, timeout=timeout)
            return p.returncode, p.stdout.decode("utf-8", "replace"), \
                p.stderr.decode("utf-8", "replace")
        if password:
            # 有密码：直接用 pty，避免先跑一次失败连接浪费 MaxStartups 额度
            return _ssh_exec_pty(cmd, password, timeout)
        # 无密码：尝试密钥免密
        p = subprocess.run(cmd, capture_output=True, timeout=timeout, input=b"")
        out = p.stdout.decode("utf-8", "replace")
        err = p.stderr.decode("utf-8", "replace")
        return p.returncode, out, err
    except subprocess.TimeoutExpired:
        return -1, "", "超时"
    except Exception as e:
        return -1, "", safe_log(str(e))


def _ssh_exec_pty(cmd, password, timeout=30):
    """
    用 pty.fork() 创建带控制终端的子进程，这样 OpenSSH 会把密码提示写到
    /dev/tty 并能从终端读到密码。这是在无 sshpass 环境下最可靠的方式。
    """
    import pty
    import select
    import signal

    pid, fd = pty.fork()
    if pid == 0:
        # 子进程：执行 ssh
        try:
            os.execvp(cmd[0], cmd)
        except Exception:
            os._exit(127)

    buf = b""
    sent = False
    rc = -1
    deadline = time.time() + timeout
    while time.time() < deadline:
        r, _, _ = select.select([fd], [], [], 0.3)
        if r:
            try:
                chunk = os.read(fd, 4096)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            low = buf.lower()
            if not sent and (b"'s password:" in low or b"password:" in low
                             or b"passphrase:" in low):
                try:
                    os.write(fd, (password + "\n").encode())
                    sent = True
                except OSError:
                    break
        wpid, status = os.waitpid(pid, os.WNOHANG)
        if wpid:
            try:
                rc = os.waitstatus_to_exitcode(status)
            except Exception:
                rc = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -1
            break
    else:
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except Exception:
            pass
    # 若循环因读到 EOF 退出但还没拿到 rc，补一次等待
    if rc == -1:
        try:
            wpid, status = os.waitpid(pid, os.WNOHANG)
            if wpid:
                rc = os.waitstatus_to_exitcode(status)
        except Exception:
            pass
    # 尝试收尾：读取剩余输出
    try:
        while True:
            r, _, _ = select.select([fd], [], [], 0.1)
            if not r:
                break
            c = os.read(fd, 4096)
            if not c:
                break
            buf += c
    except OSError:
        pass
    try:
        os.close(fd)
    except Exception:
        pass
    return rc, buf.decode("utf-8", "replace"), ""


def scp_transfer(host, user, password, src, dst, to_remote=True, timeout=180):
    """SCP 传文件。src/dst 为本地/远程路径"""
    if to_remote:
        remote_spec = "%s@%s:%s" % (user, host, dst)
        cmd = ["scp", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
               src, remote_spec]
    else:
        remote_spec = "%s@%s:%s" % (user, host, src)
        cmd = ["scp", "-o", "StrictHostKeyChecking=no",
               "-o", "UserKnownHostsFile=/dev/null", "-o", "LogLevel=ERROR",
               remote_spec, dst]
    sshpass = _which("sshpass")
    try:
        if sshpass and password:
            p = subprocess.run([sshpass, "-p", password] + cmd,
                               capture_output=True, timeout=timeout)
            return p.returncode, p.stderr.decode("utf-8", "replace")
        if password:
            rc, out, _ = _ssh_exec_pty(cmd, password, timeout)
            return rc, out
        p = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return p.returncode, p.stderr.decode("utf-8", "replace")
    except Exception as e:
        return -1, safe_log(str(e))


# ---------------------------------------------------------------------------
# SSH 远程文件操作（SMB 不可用时的回退通道）
# ---------------------------------------------------------------------------
def _q(path):
    """给远程 shell 路径加单引号，防止空格/特殊字符。"""
    return "'" + str(path).replace("'", "'\\''") + "'"


def ssh_list_detail(host, user, password, remote_dir, timeout=30):
    """
    通过 SSH 列出远程目录，返回 [{name, is_dir, size, mtime}]，
    与 smb_list_detail 的返回结构一致，供 Device.list_db_files 复用。
    用 `ls -l --time-style=+%Y-%m-%d %H:%M:%S`（CoreELEC/LibreELEC 的
    busybox/coreutils ls 均支持 --time-style；不支持时回退到无 mtime）。
    """
    cmd = ("ls -la --time-style=long-iso %s 2>/dev/null" % _q(remote_dir))
    rc, out, _ = ssh_exec(host, user, password, cmd, timeout=timeout)
    result = []
    for line in (out or "").splitlines():
        parts = line.split()
        # -rw-r--r-- 1 root root 1234 2026-11-20 09:49 name
        if len(parts) < 8 or parts[0][:1] not in ("-", "d"):
            continue
        typ, size_s = parts[0], None
        try:
            size_s = int(parts[4])
        except (ValueError, IndexError):
            continue
        name = parts[-1]
        if name in (".", ".."):
            continue
        is_dir = typ[:1] == "d"
        # 解析 yyyy-mm-dd hh:mm 或 hh:mm(当年)
        mt = None
        try:
            date_s, time_s = parts[5], parts[6]
            y, mo, d = [int(x) for x in date_s.split("-")]
            hh, mm = [int(x) for x in time_s.split(":")[:2]]
            mt = datetime.datetime(y, mo, d, hh, mm)
        except Exception:
            pass
        result.append({"name": name, "is_dir": is_dir,
                       "size": size_s, "mtime": mt})
    return result


def ssh_mkdir(host, user, password, remote_dir, timeout=30):
    """SSH 版建目录（mkdir -p），返回 (rc, out)。"""
    cmd = "mkdir -p %s" % _q(remote_dir)
    return ssh_exec(host, user, password, cmd, timeout=timeout)


def ssh_exists(host, user, password, remote_path, timeout=30):
    """SSH 版判断文件/目录是否存在。"""
    rc, _, _ = ssh_exec(host, user, password,
                        "test -e %s" % _q(remote_path), timeout=timeout)
    return rc == 0


def ssh_list_files_recursive(host, user, password, remote_dir, timeout=60):
    """SSH 版递归列文件，返回 {rel: size}。用 find + stat 规避 ls 格式差异。"""
    # 输出 '相对路径<TAB>字节数'，逐行解析
    cmd = ("find %s -type f -printf '%%P\\t%%s\\n' 2>/dev/null" % _q(remote_dir))
    rc, out, _ = ssh_exec(host, user, password, cmd, timeout=timeout)
    result = {}
    for line in (out or "").splitlines():
        if "\t" not in line:
            continue
        rel, size_s = line.rsplit("\t", 1)
        try:
            result[rel.replace("\\", "/")] = int(size_s)
        except ValueError:
            continue
    return result


def ssh_batch_put(host, user, password, items, remote_base, timeout=240,
                  progress=None):
    """
    SSH 版批量上传：items=[(rel_path, local_path)]。
    用 Python 打包 tar -> scp 一次 -> 远端 tar 解包，避免逐文件 scp。
    返回成功上传的文件数。
    """
    import tarfile
    if not items:
        return 0
    fd, tar_path = tempfile.mkstemp(prefix="lsyn_put_", suffix=".tar")
    os.close(fd)
    remote_tar = "/tmp/.lsyn_put_%d.tar" % int(time.time() * 1000) % 100000000
    try:
        with tarfile.open(tar_path, "w") as tf:
            for rel, local in items:
                tf.add(local, arcname=rel.replace("\\", "/"))
        rc, _ = scp_transfer(host, user, password, tar_path, remote_tar,
                             to_remote=True, timeout=timeout)
        if rc != 0:
            return 0
        ssh_exec(host, user, password,
                 "tar -C %s -xf %s 2>/dev/null; rm -f %s" %
                 (_q(remote_base), _q(remote_tar), _q(remote_tar)),
                 timeout=timeout)
        if progress:
            progress(len(items), len(items))
        return len(items)
    finally:
        try:
            os.remove(tar_path)
        except Exception:
            pass
        try:
            ssh_exec(host, user, password, "rm -f %s" % _q(remote_tar),
                     timeout=15)
        except Exception:
            pass


def ssh_batch_get(host, user, password, rels, remote_base, local_dir,
                  timeout=240, progress=None):
    """
    SSH 版批量下载：rels=[相对路径]，保持目录结构解到 local_dir。
    远端 tar 打包 -> scp 一次 -> 本地解包。返回成功文件数。
    """
    import tarfile
    if not rels:
        return 0
    remote_tar = "/tmp/.lsyn_get_%d.tar" % int(time.time() * 1000) % 100000000
    arglist = " ".join(_q(r.replace("\\", "/")) for r in rels)
    rc, _, _ = ssh_exec(
        host, user, password,
        "cd %s && tar -cf %s %s 2>/dev/null" %
        (_q(remote_base), _q(remote_tar), arglist), timeout=timeout)
    if rc != 0:
        return 0
    local_tar = os.path.join(local_dir, ".batch.tar")
    rc, _ = scp_transfer(host, user, password, remote_tar, local_tar,
                         to_remote=False, timeout=timeout)
    try:
        ssh_exec(host, user, password, "rm -f %s" % _q(remote_tar), timeout=15)
    except Exception:
        pass
    if rc != 0 or not os.path.exists(local_tar):
        return 0
    count = 0
    try:
        with tarfile.open(local_tar) as tf:
            for m in tf.getmembers():
                if m.isfile():
                    count += 1
            try:
                tf.extractall(local_dir)
            except TypeError:  # Python 2 兼容
                for m in tf.getmembers():
                    tf.extract(m, local_dir)
    finally:
        try:
            os.remove(local_tar)
        except Exception:
            pass
    if progress:
        progress(count, len(rels))
    return count


# ---------------------------------------------------------------------------
# SMB 封装
# ---------------------------------------------------------------------------
def smb_base(host, share, user, password):
    """返回 smbclient 基础命令与认证参数"""
    cmd = ["smbclient", "//%s/%s" % (host, share), "-N"]
    authfile = None
    if user:
        fd, authfile = tempfile.mkstemp(prefix="ls_smb_")
        with os.fdopen(fd, "w") as f:
            f.write("username=%s\npassword=%s\n" % (user, password))
        try:
            os.chmod(authfile, 0o600)
        except Exception:
            pass
        cmd = ["smbclient", "//%s/%s" % (host, share), "-A", authfile]
    return cmd, authfile


def _clean_authfile(path):
    if path:
        try:
            os.remove(path)
        except Exception:
            pass


def smb_run(host, share, user, password, commands, timeout=60):
    """
    执行一条或多条 smbclient 命令（用 -c，分号分隔）。
    返回 (rc, output)。output 已做脱敏。

    注意：Kodi 内嵌 Python 运行时，脚本进程的 stdout 常被重定向到 Kodi 日志，
    subprocess 的 capture_output 管道可能拿不到 smbclient 的完整输出（表现为
    命令成功但 out 为空，导致 ls 解析不到文件、mtime 显示“未知”）。
    因此这里改用「输出到临时文件再读取」的方式，彻底绕开 stdout 管道问题。
    """
    cmd, authfile = smb_base(host, share, user, password)
    outfile = None
    try:
        full = cmd + ["-c", "; ".join(commands)]
        fd, outfile = tempfile.mkstemp(prefix="ls_smbout_")
        os.close(fd)
        with open(outfile, "wb") as fh:
            try:
                p = subprocess.run(full, stdout=fh, stderr=subprocess.STDOUT,
                                   timeout=timeout)
                rc = p.returncode
            except subprocess.TimeoutExpired:
                return -1, "超时"
        with open(outfile, "rb") as fh:
            out = fh.read().decode("utf-8", "replace")
        return rc, out
    finally:
        _clean_authfile(authfile)
        if outfile:
            try:
                os.remove(outfile)
            except Exception:
                pass


_LS_LINE_RE = re.compile(
    r"^\s*(\S+)\s+([DNA])\s+(\d+)\s+"
    r"((?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"\d{1,2}\s+\d{2}:\d{2}:\d{2}\s+\d{4})", re.I)


_MONTH_NUM = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
              "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_LS_TIME_RE = re.compile(
    r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
    r"(\d{1,2})\s+(\d{2}):(\d{2}):(\d{2})\s+(\d{4})", re.I)


def _parse_ls_time(text):
    """解析 smbclient ls 行里的时间，如 'Wed Nov 18 16:57:19 2026'。
    不用 datetime.strptime——Kodi 内嵌 Python 里它可能被其它插件置为 None
    （报 'NoneType' object is not callable），改用正则提取数字手工构造。"""
    m = _LS_TIME_RE.search(text)
    if not m:
        return None
    mon = _MONTH_NUM.get(m.group(1).lower())
    if not mon:
        return None
    try:
        return datetime.datetime(int(m.group(6)), mon, int(m.group(2)),
                                 int(m.group(3)), int(m.group(4)), int(m.group(5)))
    except Exception:
        return None


def smb_list(host, share, user, password, path):
    """列出 SMB 共享路径下的文件/目录名"""
    detail = smb_list_detail(host, share, user, password, path)
    return [d["name"] for d in detail]


def smb_list_detail(host, share, user, password, path):
    """
    一次 smbclient ls 解析出文件元数据，避免逐文件 allinfo（在 Kodi 进程内
    allinfo 的 write_time 常解析失败，导致误回退 SSH 弹密码窗）。
    返回 [{name, is_dir, size, mtime}]。
    类型 N=普通 / A=存档 / D=目录。
    """
    p = path.replace("/", "\\").strip("\\")
    cmds = []
    if p:
        cmds.append('cd "%s"' % p)
    cmds.append("ls")
    rc, out = smb_run(host, share, user, password, cmds)
    if rc != 0 and not out:
        return []
    result = []
    for line in out.splitlines():
        m = _LS_LINE_RE.match(line)
        if not m:
            continue
        name, typ, size, timestr = m.group(1), m.group(2), int(m.group(3)), m.group(4)
        if name in (".", ".."):
            continue
        result.append({
            "name": name,
            "is_dir": (typ.upper() == "D"),
            "size": size,
            "mtime": _parse_ls_time(timestr),
        })
    return result


def _parse_smb_time(text):
    """解析 allinfo 里的 write_time 为 datetime"""
    m = re.search(r"write_time:\s*(.+)", text)
    if not m:
        return None
    s = m.group(1).strip()
    # 去掉时区缩写 (CST 等) 和多余空格
    s = re.sub(r"\s+[A-Z]{2,5}$", "", s)
    s = re.sub(r"\s+", " ", s)
    return _parse_ls_time(s)


def smb_stat(host, share, user, password, path):
    """返回 (mtime:datetime, size:int) 或 (None,None)"""
    p = path.replace("/", "\\").strip("\\")
    rc, out = smb_run(host, share, user, password, ['allinfo "%s"' % p])
    if rc != 0:
        return None, None
    mt = _parse_smb_time(out)
    size = None
    m = re.search(r"size:\s*(\d+)", out)
    if m:
        size = int(m.group(1))
    return mt, size


def smb_get(host, share, user, password, remote_path, local_path, timeout=180):
    rp = remote_path.replace("/", "\\").strip("\\")
    rc, out = smb_run(host, share, user, password,
                      ['get "%s" "%s"' % (rp, local_path)], timeout)
    ok = os.path.exists(local_path)
    return (0 if ok else rc), out


def smb_put(host, share, user, password, local_path, remote_path, timeout=180):
    rp = remote_path.replace("/", "\\").strip("\\")
    rc, out = smb_run(host, share, user, password,
                      ['put "%s" "%s"' % (local_path, rp)], timeout)
    return rc, out


def smb_batch(host, share, user, password, commands, batch_size=40, timeout=120,
              progress=None):
    """
    在一个（或少量）smbclient 会话里批量执行命令，避免每个文件启动一个进程。
    commands: smbclient 命令字符串列表，如 ['get "a" "b"', 'put "c" "d"']
    progress(done, total) 可选
    """
    total = len(commands)
    done = 0
    for i in range(0, total, batch_size):
        chunk = commands[i:i + batch_size]
        smb_run(host, share, user, password, chunk, timeout=timeout)
        done += len(chunk)
        if progress:
            progress(done, total)
    return done


def smb_mkdir(host, share, user, password, path):
    p = path.replace("/", "\\").strip("\\")
    return smb_run(host, share, user, password, ['mkdir "%s"' % p])


# ---------------------------------------------------------------------------
# 设备信息解析
# ---------------------------------------------------------------------------
def parse_running_db_versions(log_text):
    """从 kodi.log 文本解析最新出现的 Running database version MyVideosNNN / TexturesNN"""
    video = texture = None
    for line in log_text.splitlines():
        m = re.search(r"Running database version\s+(MyVideos)(\d+)", line, re.I)
        if m:
            video = int(m.group(2))
        m = re.search(r"Running database version\s+(Textures)(\d+)", line, re.I)
        if m:
            texture = int(m.group(2))
    return video, texture


def read_remote_kodi_log(resolver, host, kodi_log_path):
    """通过 SSH 读取远程 kodi.log；返回文本或 None"""
    try:
        user, pwd = resolver.resolve("ssh", host,
                                     lambda u, p: ssh_test(u, p, host),
                                     reason="读取设备日志")
        rc, out, err = ssh_exec(host, user, pwd,
                                "cat %s 2>/dev/null" % _shquote(kodi_log_path))
        if out and "Running database version" in out:
            return out
        if rc == 0 and out:
            return out
    except Exception as e:
        log("读取远程日志失败: %s" % e, "error")
    return None


def _shquote(p):
    return "'" + str(p).replace("'", "'\\''") + "'"


def ssh_test(user, password, host):
    rc, out, err = ssh_exec(host, user, password, "echo OK", timeout=12)
    # 以输出内容为准（pty 下 rc 可能因 waitpid 时序为 -1）
    return "OK" in out and "Permission denied" not in out


def netbios_hostname(host):
    """
    通过 NetBIOS(nmblookup) 获取远程主机名，无需任何凭据、无需 SSH。
    在 CoreELEC/LibreELEC 上 nmblookup 由 samba 提供，通常可用。
    返回主机名字符串或 None。
    """
    nb = _which("nmblookup")
    if not nb:
        return None
    try:
        p = subprocess.run([nb, "-A", host], capture_output=True, timeout=8)
        out = p.stdout.decode("utf-8", "replace") + p.stderr.decode("utf-8", "replace")
        # 形如: "\tLIBREELEC       <00> -         B <ACTIVE>"
        for line in out.splitlines():
            m = re.match(r"^\s*(\S+)\s+<00>\s+-\s+[BHN]\s*<ACTIVE>", line)
            if m:
                name = m.group(1).strip()
                # 排除组名 WORKGROUP 等
                if name.upper() not in ("WORKGROUP", "WORKGROUP "):
                    return name
        # 兜底：任意 <00> <ACTIVE> 行的名字
        for line in out.splitlines():
            m = re.match(r"^\s*(\S+)\s+<00>", line)
            if m and m.group(1).upper() != "WORKGROUP":
                return m.group(1).strip()
    except Exception:
        pass
    return None


def read_hostname(resolver, host):
    """
    获取远程主机名。优先 nmblookup（无凭据）；仅在确实失败时才回退 SSH。
    注意：在 Kodi 进程内 pty.fork()+waitpid 会被 Kodi 的 SIGCHLD handler 干扰，
    SSH 密码认证不可靠，因此这里默认不主动触发 SSH，避免无谓弹窗。
    """
    name = netbios_hostname(host)
    if name:
        return name
    return None


def smb_test(user, password, host, share="Userdata"):
    """返回 bool：能否访问该 SMB 共享"""
    names = smb_list(host, share, user, password, "")
    return bool(names)
