#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
凭据管理与日志脱敏模块
================================================================
需求：
- SSH 默认 root/coreelec、root/libreelec；SMB 默认空用户/空密码
- 默认凭据失败时弹窗询问用户
- 用户输入的凭据可持久化保存，下次直接使用
- 密码绝不出现在日志中（统一脱敏）

存储位置: special://userdata/addon_data/script.librarysyn/credentials.json
权限: 0600（尝试 chmod，Windows/部分 FS 忽略则跳过）
"""
import json
import os
import re

# 默认凭据（仅用于尝试，不作为"用户输入的密码"写入日志）
SSH_DEFAULTS = [("root", "coreelec"), ("root", "libreelec"), ("root", "")]
SMB_DEFAULTS = [("", ""), ("guest", "")]
# Kodi Web 服务器(HTTP JSON-RPC) 默认凭据：kodi/kodi，以及空密码
HTTP_DEFAULTS = [("kodi", "kodi"), ("kodi", "")]

REDACT = "***"


# ---------------------------------------------------------------------------
# 日志脱敏
# ---------------------------------------------------------------------------
_SECRET_VALUES = set()          # 运行时登记的所有明文密码
_SECRET_KEYS = re.compile(
    r"(password|passwd|pwd|pass|secret|token|apikey|api_key)", re.I)


def register_secret(value):
    """登记一个需要脱敏的明文值"""
    if value and isinstance(value, str) and len(value) >= 1:
        _SECRET_VALUES.add(value)


def sanitize(text):
    """对任意文本做脱敏：替换已知密码明文 + 常见 key=value 模式"""
    s = str(text)
    # 1) 替换已知的明文密码
    for secret in sorted(_SECRET_VALUES, key=len, reverse=True):
        if secret:
            s = s.replace(secret, REDACT)
    # 2) 替换 key=value / key: value 形式的敏感值（仅限同一行，且排除常见的
    #    非敏感占位值，避免把 ssh 输出里的 "password: \nOK" 中的 OK 脱敏掉）
    _NON_SECRET = {"ok", "yes", "no", "true", "false", "none", "null", "***", "-"}
    def repl_kv(m):
        key, quote, val = m.group(1), m.group(2), m.group(3)
        if val.strip().lower() in _NON_SECRET or val.startswith("***"):
            return m.group(0)
        return key + quote + REDACT
    s = re.sub(r"(\b(?:password|passwd|pwd|pass|secret|token|api[_-]?key)\b\s*[=:]\s*)(['\"]?)([^\s,'\"}\)\r\n]+)",
               repl_kv, s)
    # 3) SSH/SMB 命令行里的 -u user%pass 形式
    s = re.sub(r"(-u\s+[^:\s%]+)(%)([^\s'\"]+)",
               lambda m: m.group(1) + m.group(2) + REDACT, s)
    return s


def safe_log(msg):
    """返回可安全写入日志的文本"""
    return sanitize(msg)


# ---------------------------------------------------------------------------
# 凭据存储
# ---------------------------------------------------------------------------
class CredentialStore:
    def __init__(self, paths, ui=None, logger=None):
        """
        paths: 提供 special_path() 的对象（kodi_compat）
        ui: 提供 ask_credentials(title, default_user, default_pass, protocol) 的对象
        logger: 可选日志回调（会接收已脱敏文本）
        """
        self.paths = paths
        self.ui = ui
        self.logger = logger
        self.data = {"ssh": {}, "smb": {}}
        self.path = self._config_path()
        self._load()

    def _config_path(self):
        base = self.paths.special_path(
            "special://userdata/addon_data/script.librarysyn")
        try:
            os.makedirs(base, exist_ok=True)
        except Exception:
            pass
        return os.path.join(base, "credentials.json")

    def _log(self, msg):
        if self.logger:
            self.logger(safe_log(msg))

    def _load(self):
        try:
            if os.path.exists(self.path):
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                for proto in ("ssh", "smb"):
                    if isinstance(d.get(proto), dict):
                        self.data[proto].update(d[proto])
                self._log("凭据已加载: %s" % self.path)
        except Exception as e:
            self._log("凭据读取失败(忽略): %s" % e)

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
            try:
                os.chmod(self.path, 0o600)
            except Exception:
                pass
            self._log("凭据已保存")
            return True
        except Exception as e:
            self._log("凭据保存失败: %s" % e)
            return False

    @staticmethod
    def _key(host, user):
        return "%s|%s" % (host, user or "")

    def remember(self, protocol, host, user, password):
        """记住凭据；登记密码用于脱敏"""
        protocol = protocol.lower()
        register_secret(password)
        key = self._key(host, user)
        self.data.setdefault(protocol, {})[key] = {
            "user": user or "", "password": password or ""
        }
        # 同时记录该主机最后成功的用户，便于下次直接用
        self.data.setdefault(protocol, {})["last_user@" + host] = user or ""
        self._save()

    def get_saved(self, protocol, host):
        """返回该主机最近保存的 (user, password) 列表；无则 []"""
        protocol = protocol.lower()
        d = self.data.get(protocol, {})
        last_user = d.get("last_user@" + host)
        result = []
        if last_user is not None:
            rec = d.get(self._key(host, last_user))
            if rec:
                result.append((rec.get("user", ""), rec.get("password", "")))
        # 其它保存过的用户
        for k, v in d.items():
            if k.startswith("last_user@") or k == self._key(host, last_user or ""):
                continue
            if k.startswith(host + "|") and isinstance(v, dict):
                pair = (v.get("user", ""), v.get("password", ""))
                if pair not in result:
                    result.append(pair)
        for u, p in result:
            register_secret(p)
        return result

    def forget(self, protocol, host):
        """清除某主机已保存的凭据。默认/已存凭据全部失败时调用，
        避免旧的错误密码在弹窗循环里被判为“已尝试过”而反复提示更换。"""
        protocol = protocol.lower()
        d = self.data.get(protocol, {})
        remove = [k for k in list(d.keys())
                  if k == "last_user@" + host or k.startswith(host + "|")]
        for k in remove:
            d.pop(k, None)
        if remove:
            self._save()

    def defaults(self, protocol):
        proto = protocol.lower()
        if proto == "smb":
            lst = list(SMB_DEFAULTS)
        elif proto == "http":
            lst = list(HTTP_DEFAULTS)
        else:
            lst = list(SSH_DEFAULTS)
        for u, p in lst:
            register_secret(p)
        return lst

    def candidates(self, protocol, host):
        """
        生成尝试顺序：已保存凭据 -> 默认凭据；去重
        返回 [(user, password, source)]，source in {'saved','default'}
        """
        seen = set()
        out = []
        for u, p in self.get_saved(protocol, host):
            k = (u or "", p or "")
            if k not in seen:
                seen.add(k)
                out.append((u, p, "saved"))
        for u, p in self.defaults(protocol):
            k = (u or "", p or "")
            if k not in seen:
                seen.add(k)
                out.append((u, p, "default"))
        return out

    def prompt(self, protocol, host, reason=""):
        """
        弹窗询问凭据。返回 (user, password) 或 None（取消）。
        凭据默认自动记住（无需询问用户）。用户输入后登记密码用于脱敏。
        """
        if not self.ui:
            return None
        proto = protocol.lower()
        proto_label = {"smb": "SMB", "ssh": "SSH", "http": "HTTP/Web"}.get(proto, "SSH")
        title = "需要%s凭据" % proto_label
        default_user, default_pass = ("", "")
        saved = self.get_saved(protocol, host)
        if saved:
            default_user, default_pass = saved[0]
        elif proto == "ssh":
            default_user = "root"
        elif proto == "http":
            default_user = "kodi"
        msg = "设备 %s" % host
        if reason:
            msg += "\n原因: %s" % reason
        res = self.ui.ask_credentials(title, msg, default_user, default_pass)
        if not res:
            return None
        user, password = res
        register_secret(password)
        # 默认记住凭据
        self.remember(protocol, host, user, password)
        return (user, password)


class CredentialResolver:
    """
    为某台设备解析可用凭据：依次尝试候选，失败回调 test(user,password)；
    全部失败则弹窗，用户取消则抛 ValueError。
    """

    def __init__(self, store, logger=None):
        self.store = store
        self.logger = logger

    def resolve(self, protocol, host, test_func, reason=""):
        """
        test_func(user, password) -> bool（不得记录密码，内部自行判断）
        返回 (user, password)
        """
        def log(m):
            if self.logger:
                self.logger(safe_log(m))
        tried = set()
        for user, password, source in self.store.candidates(protocol, host):
            key = (user or "", password or "")
            if key in tried:
                continue
            tried.add(key)
            log("尝试%s凭据[%s] 用户=%s@%s" %
                (protocol.upper(), source, user or "(空)", host))
            try:
                if test_func(user, password):
                    if source == "default" and user:
                        # 默认凭据成功也记住，方便以后（用户可在设置里删除）
                        self.store.remember(protocol, host, user, password)
                    return (user, password)
            except Exception as e:
                log("凭据测试异常: %s" % e)
        # 默认与已保存都失败 -> 先清除该主机的旧凭据（避免“已尝试过”死循环），
        # 再询问用户（默认记住）
        self.store.forget(protocol, host)
        tried.clear()
        for _ in range(3):  # 最多询问 3 次
            res = self.store.prompt(protocol, host, reason=reason)
            if not res:
                break
            user, password = res
            key = (user or "", password or "")
            if key in tried:
                # 用户输入了和上一次相同的错误凭据：提示更换，但不清空已保存，
                # 让用户可以重新输入正确值
                reason = "该凭据不正确，请更换"
                continue
            tried.add(key)
            try:
                if test_func(user, password):
                    # prompt() 已默认记住，此处确保成功即持久化
                    self.store.remember(protocol, host, user, password)
                    return (user, password)
            except Exception as e:
                log("凭据测试异常: %s" % e)
            reason = "凭据不正确或连接失败"
        raise ValueError("无法获取设备 %s 的有效 %s 凭据" %
                         (host, protocol.upper()))

    def resolve_silent(self, protocol, host, test_func):
        """
        只尝试已保存 + 默认凭据，绝不弹窗；成功返回 (user, password)，
        否则返回 None。用于通道自动探测：判断某协议当前是否可用而不打扰用户。
        """
        def log(m):
            if self.logger:
                self.logger(safe_log(m))
        tried = set()
        for user, password, source in self.store.candidates(protocol, host):
            key = (user or "", password or "")
            if key in tried:
                continue
            tried.add(key)
            try:
                if test_func(user, password):
                    if source == "default" and user:
                        self.store.remember(protocol, host, user, password)
                    return (user, password)
            except Exception:
                pass
        return None
