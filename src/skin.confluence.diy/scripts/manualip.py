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
CoreELEC 网络设置脚本
运行方式：RunScript(special://skin/scripts/manualip.py)

功能：
  1. 顶层选择窗口：
     - 无线网络配置：扫描 WiFi 列表，选择信号后连接（开放网络直连，加密网络输入密码）
     - 手动设定IP地址：进入原有的手动 IP 设置流程
     - 遥控器蓝牙配对：执行 RunScript(special://skin/scripts/lebtfix.py)
  2. 手动 IP 流程：
     - 读取当前网络信息（IP / 子网掩码 / 网关 / DNS）
     - 主选择窗口逐项显示，选择某一项即可输入新值
     - 点击“确定”后通过 ConnMan 写入静态 IP 配置（重启后依然有效）
     - 也可选择“回到 DHCP 自动获取 IP 地址”恢复自动获取
     - 直接按返回键关闭窗口表示取消，不做任何修改
     - 弹出结果窗口显示设置结果

说明：CoreELEC 使用 ConnMan 管理网络，静态 IP 通过 connmanctl config 设置，
      配置保存在 /storage/.cache/connman/<service>/settings，重启不丢失。
      WiFi 密码通过 connmanctl 的 agent 通道提交（pty 伪终端）。
"""

import os
import re
import socket
import subprocess
import time

import xbmc
import xbmcgui

LOG_TAG = "[manualip] "

# 可编辑项目：(内部键, 显示名称)
FIELDS = (
    ("ip", "IP 地址"),
    ("mask", "子网掩码"),
    ("gateway", "默认网关"),
    ("dns", "DNS 服务器"),
)

# ConnMan 的 Method 值 -> 窗口标题显示文本
MODE_LABELS = {
    "manual": "静态地址-manual",
    "dhcp": "自动获取-DHCP",
}

# ConnMan 的 Security 值 -> 显示文本
SECURITY_LABELS = {
    "none": "开放网络",
    "psk": "需密码",
    "wep": "需密码-WEP",
    "ieee8021x": "企业级认证",
}

# 脚本暂不支持的认证方式
UNSUPPORTED_SECURITY = ("ieee8021x", "wpa2-eap", "eap")


def mode_label(method):
    """把 ConnMan 的 Method 值转成标题里的友好文字。"""
    return MODE_LABELS.get((method or "").strip().lower(), method or "未知")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def log(message, level=xbmc.LOGINFO):
    """统一日志输出，方便在 kodi.log 中排查问题。"""
    xbmc.log(LOG_TAG + str(message), level)


def run_cmd(argv, timeout=15):
    """执行命令并返回 (返回码, 输出文本)，不抛异常。"""
    proc = None
    try:
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
        )
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        if proc is not None:
            proc.kill()
            proc.communicate()
        return -1, "命令执行超时"
    except Exception as exc:  # noqa: BLE001 - 脚本层需要吞掉所有异常
        return -1, str(exc)


def bracket_value(text, key):
    """从 connmanctl 输出中取出 `Key = [ ... ]` 的方括号内容。"""
    match = re.search(r"^\s*" + re.escape(key) + r"\s*=\s*\[(.*?)\]", text, re.M)
    return match.group(1) if match else ""


def detail_value(text, key):
    """从 connmanctl services <service> 输出中取简单字段值。"""
    match = re.search(r"^\s*" + re.escape(key) + r"\s*=\s*(.*?)\s*$", text, re.M)
    return match.group(1).strip() if match else ""


def key_values(text):
    """把 'A=1, B=2' 解析成字典。"""
    result = {}
    for part in text.split(","):
        if "=" in part:
            key, value = part.split("=", 1)
            result[key.strip()] = value.strip()
    return result


def prefix_to_mask(prefix):
    """把 /24 这类前缀长度转换成 255.255.255.0。"""
    try:
        bits = int(prefix)
        if 0 <= bits <= 32:
            value = (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF
            return socket.inet_ntoa(value.to_bytes(4, "big"))
    except (TypeError, ValueError):
        pass
    return ""


# ---------------------------------------------------------------------------
# 读取当前网络信息
# ---------------------------------------------------------------------------
def find_service():
    """找到当前连接的 ConnMan 服务名（有线或无线均可）。

    纯无线环境下没有 ethernet_ 服务，必须把 wifi_ 服务也算进来，
    否则手动设 IP 会因读不到服务而直接弹出“未能读取”后退出。
    行首的 * 表示当前已连接，优先返回它；否则退回第一个可用服务。
    """
    ret, out = run_cmd(["connmanctl", "services"])
    first, connected = "", ""
    for line in out.splitlines():
        match = re.search(r"((?:ethernet|wifi)_[0-9a-zA-Z_]+)", line)
        if not match:
            continue
        service = match.group(1)
        if not first:
            first = service
        # 行首的 * 表示当前已连接（如 "*AR Wired" / "*A  EC225"）
        if line.lstrip().startswith("*"):
            connected = service
    return connected or first


def read_network_info():
    """读取当前 IP / 掩码 / 网关 / DNS。"""
    info = {
        "service": "",
        "iface": "",
        "ip": "",
        "mask": "",
        "gateway": "",
        "dns": "",
        "method": "",
    }

    service = find_service()
    info["service"] = service
    log("ConnMan 服务: %s" % (service or "未找到"))

    if service:
        ret, out = run_cmd(["connmanctl", "services", service])
        log("connmanctl services 返回码: %s" % ret)

        eth = bracket_value(out, "Ethernet")
        iface_match = re.search(r"Interface=([^,\]]+)", eth)
        if iface_match:
            info["iface"] = iface_match.group(1).strip()

        ipv4 = key_values(bracket_value(out, "IPv4"))
        ipv4_cfg = key_values(bracket_value(out, "IPv4.Configuration"))
        info["ip"] = ipv4.get("Address", "")
        info["mask"] = ipv4.get("Netmask", "")
        info["gateway"] = ipv4.get("Gateway", "")
        # 切到 DHCP 时 ConnMan 会短暂清空 IPv4 行，此时 IPv4.Configuration
        # 里的 Method 仍是可信的，用它兜底，避免标题显示“未知”
        info["method"] = ipv4.get("Method", "") or ipv4_cfg.get("Method", "")

        nameservers = bracket_value(out, "Nameservers")
        info["dns"] = " ".join(
            item.strip() for item in nameservers.split(",") if item.strip()
        )

    # ConnMan 没给出完整信息时，用系统命令兜底。
    # 纯无线环境下没有 eth0 地址，需要把 wlan 接口一起探测。
    iface = info["iface"] or "eth0"

    if not info["ip"]:
        for candidate in [iface, "eth0", "wlan0", "wlan1"]:
            if not candidate:
                continue
            ret, out = run_cmd(["ip", "-4", "addr", "show", "dev", candidate])
            match = re.search(r"inet\s+(\d+\.\d+\.\d+\.\d+)/(\d+)", out)
            if match:
                info["ip"] = match.group(1)
                info["mask"] = prefix_to_mask(match.group(2))
                info["iface"] = candidate
                break

    if not info["gateway"]:
        for candidate in [info["iface"] or iface, "eth0", "wlan0", "wlan1"]:
            if not candidate:
                continue
            ret, out = run_cmd(["ip", "route", "show", "default", "dev", candidate])
            match = re.search(r"via\s+(\d+\.\d+\.\d+\.\d+)", out)
            if match:
                info["gateway"] = match.group(1)
                break

    if not info["dns"]:
        try:
            with open("/etc/resolv.conf", "r", encoding="utf-8", errors="replace") as fh:
                info["dns"] = " ".join(
                    re.findall(r"^\s*nameserver\s+(\S+)", fh.read(), re.M)
                )
        except Exception:  # noqa: BLE001
            pass

    log(
        "读取结果: IP=%s 掩码=%s 网关=%s DNS=%s (接口 %s, 模式 %s)"
        % (
            info["ip"] or "-",
            info["mask"] or "-",
            info["gateway"] or "-",
            info["dns"] or "-",
            iface,
            info["method"] or "-",
        )
    )
    return info


# ---------------------------------------------------------------------------
# 无线网络配置
# ---------------------------------------------------------------------------
def scan_wifi_networks():
    """扫描 WiFi，返回按信号强度排序的网络列表（同名信号只保留最强的）。"""
    log("开始扫描 WiFi 信号")
    ret, out = run_cmd(["connmanctl", "scan", "wifi"], timeout=35)
    log("scan wifi 返回码: %s, 输出: %s" % (ret, out.strip()))
    time.sleep(1.5)

    ret, out = run_cmd(["connmanctl", "services"], timeout=20)
    candidates = []
    for line in out.splitlines():
        # 形如: "  c Tineco_0380   wifi_..._managed_none"
        match = re.match(r"^\s*([*c]?)\s*(.*?)\s+(wifi_[0-9a-zA-Z_]+)\s*$", line)
        if match:
            candidates.append(match.group(3))

    networks = {}
    for service in candidates:
        ret, detail = run_cmd(["connmanctl", "services", service], timeout=10)
        name = detail_value(detail, "Name")
        security = bracket_value(detail, "Security").strip().lower()
        raw_strength = detail_value(detail, "Strength")
        try:
            strength = int(raw_strength)
        except (TypeError, ValueError):
            strength = 0
        if not name or name.startswith("wifi_"):
            continue  # 隐藏网络没有 SSID，不显示
        item = {
            "service": service,
            "name": name,
            "security": security,
            "security_label": SECURITY_LABELS.get(security, "需密码" if security else "未知"),
            "strength": strength,
        }
        old = networks.get(name)
        if old is None or strength > old["strength"]:
            networks[name] = item

    result = sorted(networks.values(), key=lambda item: item["strength"], reverse=True)
    log("扫描到 %d 个 WiFi 信号" % len(result))
    return result


def wifi_service_state(service):
    """读取某个 WiFi 服务的连接状态。"""
    ret, out = run_cmd(["connmanctl", "services", service], timeout=10)
    return detail_value(out, "State")


def wifi_service_address(service):
    """读取某个 WiFi 服务获取到的 IP。"""
    ret, out = run_cmd(["connmanctl", "services", service], timeout=10)
    return key_values(bracket_value(out, "IPv4")).get("Address", "")


def connect_wifi_service(service, password, name):
    """通过 ConnMan agent 连接 WiFi，返回 (是否成功, 说明文本)。"""
    # 延迟导入：只有真正要点 WiFi 密码时才需要，避免精简系统缺模块影响主流程。
    import pty
    import select

    # Kodi 以 Python 子解释器运行脚本，os.fork() 被禁用，不能用 pty.fork()。
    # 改为 openpty() + subprocess.Popen()，同样能让 connmanctl 拥有终端来跑 agent。
    try:
        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            ["connmanctl"],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
    except Exception as exc:  # noqa: BLE001
        return False, "无法创建连接会话：%s" % exc

    fd = master_fd

    def drain(seconds):
        """读取伪终端输出，最多等待 seconds 秒。"""
        buffer = ""
        deadline = time.time() + seconds
        while time.time() < deadline:
            if select.select([fd], [], [], 0.2)[0]:
                try:
                    chunk = os.read(fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                buffer += chunk.decode("utf-8", "replace")
        return buffer

    output = ""
    state = ""
    address = ""

    def send(text):
        """安全地往伪终端写命令，connmanctl 意外退出时不抛异常。"""
        try:
            os.write(fd, text.encode("utf-8"))
            return True
        except OSError:
            return False

    try:
        drain(1.0)
        send("agent on\n")
        output += drain(1.0)
        send("connect %s\n" % service)

        sent_password = False
        answered_retry = False
        deadline = time.time() + 35
        while time.time() < deadline:
            output += drain(0.3)
            flat = output.replace("\r", "")
            # 加密网络：agent 会提示 Passphrase?
            if not sent_password and "Passphrase?" in flat:
                sent_password = send(password + "\n")
            # 认证失败时 agent 会问 Retry (yes/no)?，统一回 no，避免卡住
            if not answered_retry and "Retry (yes/no)?" in flat:
                answered_retry = send("no\n")

            state = wifi_service_state(service)
            if state in ("ready", "online"):
                break
            if state == "failure" and (answered_retry or "ReportError" in flat):
                break

        address = wifi_service_address(service)
        log("WiFi 连接结束: state=%s, address=%s" % (state, address or "-"))

        send("quit\n")
        drain(0.5)
    finally:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass

    if state in ("ready", "online"):
        return True, "已连接到 WiFi：%s\nIP 地址：%s" % (name, address or "已获取")
    if "invalid-key" in output:
        return False, "连接失败：密码错误，请重新输入。"
    if state == "failure":
        return False, "连接失败：ConnMan 报告认证或配置失败。"
    return False, "连接超时或网络无响应，请稍后重试。"


def wifi_flow():
    """“无线网络配置”菜单项的完整流程。"""
    dialog = xbmcgui.Dialog()
    dialog.notification("无线网络配置", "正在扫描 WiFi 信号，请稍候…",
                        xbmcgui.NOTIFICATION_INFO, 2500)
    networks = scan_wifi_networks()
    if not networks:
        dialog.ok("无线网络配置", "未搜索到可用的 WiFi 信号。", "请确认 WiFi 已开启后重试。")
        return

    options = [
        "%s（%s，信号 %s%%）" % (net["name"], net["security_label"], net["strength"])
        for net in networks
    ]
    selected = dialog.select("选择 WiFi 网络", options)
    if selected == -1:
        log("用户取消 WiFi 配置")
        return

    net = networks[selected]
    if net["security"] in UNSUPPORTED_SECURITY:
        dialog.ok("无线网络配置", "该网络需要企业级认证，脚本暂不支持。")
        return

    password = ""
    if net["security"] not in ("none", ""):
        # 密码输入框隐藏明文
        pw_type = getattr(xbmcgui, "INPUT_ALPHANUM", 0)
        hide_option = getattr(xbmcgui, "ALPHANUM_HIDE_INPUT", 2)
        password = dialog.input(
            "输入 WiFi 密码（%s）" % net["name"],
            type=pw_type,
            option=hide_option,
        )
        if not password:
            log("用户取消输入 WiFi 密码")
            return

    success, message = connect_wifi_service(net["service"], password, net["name"])
    log("WiFi 连接结果: success=%s" % success)
    dialog.ok("连接成功" if success else "连接失败", message)


# ---------------------------------------------------------------------------
# 输入校验
# ---------------------------------------------------------------------------
def is_ipv4(value):
    match = re.fullmatch(
        r"(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})", (value or "").strip()
    )
    return bool(match) and all(0 <= int(octet) <= 255 for octet in match.groups())


def is_netmask(value):
    """校验是否为连续掩码，例如 255.255.255.0。"""
    if not is_ipv4(value):
        return False
    bits = 0
    for octet in value.strip().split("."):
        bits = (bits << 8) | int(octet)
    inverted = (~bits) & 0xFFFFFFFF
    return (inverted & (inverted + 1)) == 0


def split_dns(value):
    return [item for item in re.split(r"[\s,;]+", (value or "").strip()) if item]


def edit_value(key, label, current, values):
    """弹出输入窗口；返回是否真的修改了值。"""
    dialog = xbmcgui.Dialog()
    # IP 专用键盘只有数字和点号，输入 IP / 掩码 / 网关 / DNS 都比全字符键盘方便
    entered = dialog.input(
        "修改 " + label,
        defaultt=current,
        type=xbmcgui.INPUT_IPADDRESS,
    )
    if entered is None:
        return False

    new_value = entered.strip()
    if not new_value or new_value == current:
        return False

    if key == "dns":
        if not is_ipv4(new_value):
            dialog.ok("输入无效", "DNS 必须是合法的 IPv4 地址。")
            return False
        values[key] = new_value
    elif key == "gateway":
        if not is_ipv4(new_value):
            dialog.ok("输入无效", "%s 必须是合法的 IPv4 地址。" % label)
            return False
        values[key] = new_value
    else:
        if key == "mask":
            valid = is_netmask(new_value)
            tip = "子网掩码必须是合法的连续掩码，例如 255.255.255.0。"
        else:
            valid = is_ipv4(new_value)
            tip = "IP 地址必须是合法的 IPv4 地址，例如 192.168.66.176。"
        if not valid:
            dialog.ok("输入无效", tip)
            return False
        values[key] = new_value

    log("修改 %s: %s -> %s" % (label, current or "(空)", values[key]))
    return True


# ---------------------------------------------------------------------------
# 应用设置
# ---------------------------------------------------------------------------
def apply_settings(info, values):
    """把静态 IP 写入 ConnMan，返回 (是否成功, 说明文本)。"""
    service = info.get("service", "")
    if not service:
        return False, "未找到可用的网络连接（有线或无线），无法写入设置。"

    ip = values["ip"]
    mask = values["mask"]
    gateway = values["gateway"] or "0.0.0.0"
    dns_servers = split_dns(values["dns"])

    if not is_ipv4(ip) or not is_netmask(mask):
        return False, "IP 地址或子网掩码不合法，未执行任何修改。"

    command = [
        "connmanctl", "config", service,
        "--ipv4", "manual", ip, mask, gateway,
    ]
    if dns_servers:
        command += ["--nameservers"] + dns_servers[:3]

    log("执行命令: %s" % " ".join(command))
    ret, out = run_cmd(command, timeout=20)
    log("connmanctl config 返回码: %s, 输出: %s" % (ret, out.strip()))
    if ret != 0:
        return False, "写入网络配置失败：\n%s" % (out.strip() or "未知错误")

    # ConnMan 生效是异步的，稍等后回读确认
    actual = {}
    for _ in range(6):
        ret2, out2 = run_cmd(["connmanctl", "services", service])
        actual = key_values(bracket_value(out2, "IPv4"))
        if actual.get("Method") == "manual" and actual.get("Address") == ip:
            break
        time.sleep(0.5)

    actual_ns = " ".join(
        item.strip()
        for item in bracket_value(out2, "Nameservers").split(",")
        if item.strip()
    )
    matched = (
        actual.get("Method") == "manual"
        and actual.get("Address") == ip
        and actual.get("Netmask") == mask
        and (actual.get("Gateway", "") in (gateway, ""))
        and (not dns_servers or actual_ns == " ".join(dns_servers))
    )

    detail = (
        "IP 地址：%s\n"
        "子网掩码：%s\n"
        "默认网关：%s\n"
        "DNS 服务器：%s"
        % (ip, mask, gateway, " ".join(dns_servers) or "未设置")
    )

    if matched:
        return True, "静态 IP 设置成功并已生效。\n%s" % detail
    return True, "配置已写入，但回读结果与目标略有差异，请检查：\n%s" % detail


def switch_to_dhcp(info):
    """恢复 DHCP 自动获取 IP，返回 (是否成功, 说明文本)。"""
    service = info.get("service", "")
    if not service:
        return False, "未找到可用的网络连接（有线或无线），无法切换。"

    # 先切回 DHCP，再清除手动指定的 DNS，让 DNS 一并恢复自动获取
    ret, out = run_cmd(
        ["connmanctl", "config", service, "--ipv4", "dhcp"], timeout=20
    )
    log("切换 DHCP 返回码: %s, 输出: %s" % (ret, out.strip()))
    if ret != 0:
        return False, "切换 DHCP 失败：\n%s" % (out.strip() or "未知错误")

    ret_dns, out_dns = run_cmd(
        ["connmanctl", "config", service, "--nameservers"], timeout=20
    )
    log("清除手动 DNS 返回码: %s, 输出: %s" % (ret_dns, out_dns.strip()))

    # 回读确认：切 DHCP 后 ConnMan 会短暂清空 IPv4 行重新获取地址，
    # 需等到地址重新出现；同时用 IPv4.Configuration 的 Method 兜底判断模式
    method, address = "", ""
    for _ in range(30):  # 最多约 15 秒
        ret2, out2 = run_cmd(["connmanctl", "services", service])
        ipv4 = key_values(bracket_value(out2, "IPv4"))
        ipv4_cfg = key_values(bracket_value(out2, "IPv4.Configuration"))
        method = ipv4.get("Method", "") or ipv4_cfg.get("Method", "")
        address = ipv4.get("Address", "")
        if method == "dhcp" and address:
            break
        time.sleep(0.5)

    if method == "dhcp" and address:
        return True, (
            "已切换为 DHCP 自动获取 IP 地址。\n"
            "DNS 也恢复为自动获取。\n"
            "当前地址：%s" % address
        )
    if method == "dhcp":
        return True, (
            "已切换为 DHCP 自动获取 IP 地址。\n"
            "DNS 也恢复为自动获取。\n"
            "正在等待地址分配完成。"
        )
    return True, "已发送 DHCP 切换命令，网络正在重新配置，请稍候查看。"


# ---------------------------------------------------------------------------
# 手动设定 IP 地址流程
# ---------------------------------------------------------------------------
def manual_ip_flow():
    """原脚本的手动 IP 设置逻辑。"""
    log("进入手动设定 IP 地址流程")

    info = read_network_info()
    if not info["ip"]:
        xbmcgui.Dialog().ok(
            "手动设置 IP",
            "未能读取到当前网络信息。",
            "请确认网络连接正常后重试。",
        )
        return

    values = {
        "ip": info["ip"],
        "mask": info["mask"],
        "gateway": info["gateway"],
        "dns": info["dns"],
    }

    while True:
        options = []
        for key, label in FIELDS:
            options.append("%s：%s" % (label, values[key] or "未设置"))
        options.append("———— 操作 ————")
        options.append("确定（应用静态 IP）")
        options.append("回到 DHCP 自动获取 IP 地址")

        confirm_index = len(options) - 2
        dhcp_index = len(options) - 1

        selected = xbmcgui.Dialog().select(
            "手动设置 IP 地址（当前模式：%s）" % mode_label(info["method"]),
            options,
        )

        # 直接按返回键 / 点击窗口外 = 取消，不做任何修改
        if selected == -1:
            log("用户取消，未修改网络配置")
            xbmcgui.Dialog().notification(
                "手动设置 IP", "已取消，网络配置未更改", xbmcgui.NOTIFICATION_INFO, 2500
            )
            return

        if selected == dhcp_index:
            success, message = switch_to_dhcp(info)
            log("切换 DHCP 结果: success=%s" % success)
            xbmcgui.Dialog().ok(
                "设置结果" if success else "设置失败",
                message,
            )
            return

        if selected == confirm_index:
            success, message = apply_settings(info, values)
            log("应用结果: success=%s" % success)
            xbmcgui.Dialog().ok(
                "设置结果" if success else "设置失败",
                message,
            )
            return

        if 0 <= selected < len(FIELDS):
            key, label = FIELDS[selected]
            edit_value(key, label, values[key], values)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main():
    log("脚本启动")
    selected = xbmcgui.Dialog().select(
        "网络设置",
        ["无线网络配置", "手动设定IP地址", "遥控器蓝牙配对"],
    )
    if selected == -1:
        log("用户关闭顶层菜单，未做任何修改")
        return
    if selected == 0:
        wifi_flow()
    elif selected == 1:
        manual_ip_flow()
    else:
        # 遥控器蓝牙配对：交由 skin 目录下的 lebtfix.py 处理
        log("选择遥控器蓝牙配对，执行 RunScript(special://skin/scripts/lebtfix.py)")
        xbmc.executebuiltin("RunScript(special://skin/scripts/lebtfix.py)")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        import traceback

        detail = traceback.format_exc()
        log("脚本异常: %s\n%s" % (exc, detail), xbmc.LOGERROR)
        try:
            xbmcgui.Dialog().ok("网络设置", "脚本运行出错：", str(exc))
        except Exception:  # noqa: BLE001
            pass
