# -*- coding: utf-8 -*-
"""Cloudflare Anycast 智能选路（皮肤脚本与 helper 共用缓存）。

背景：国内部分地区(浙江/武汉)的本地 DNS 把 license 域名解析到不通的
CF 节点，导致系统 DNS 通路要卡满 12/30 秒超时才回退。本模块改为：
  1) 先用缓存里上次成功的 CF IP 直连（SNI/Host/证书校验仍用域名，安全等价）；
  2) 缓存失效时并发探测一组候选 IP，挑当地最快返回 200 的那个并记住；
  3) 全部失败才回退系统 DNS（最后手段）。

缓存文件 profile/netprobe/net_cache.json 由皮肤内各脚本共用，
一次探测各脚本都受益。探测走 /health（公开、不读 KV）。
"""
import os
import json
import time
import ssl
import socket
import http.client
import threading

# 通用 CF Anycast 候选池。SNI 决定落到哪个 Worker，IP 只决定接入节点，
# 所以这些 IP 只用来"连进去"，真正访问的服务仍由 host 决定。
CANDIDATES = (
    '104.21.26.28',
    '104.21.92.166',
    '104.21.18.1',
    '104.16.0.1',
    '104.16.123.96',
    '104.18.16.1',
    '172.67.168.53',
    '172.67.196.141',
    '172.70.90.1',
)
PROBE_PATH = '/health'
PROBE_TIMEOUT = 4
CACHE_TTL = 7 * 24 * 3600
UA = 'MinskNetProbe/1'


def _home():
    try:
        import xbmcvfs
        return xbmcvfs.translatePath('special://profile/')
    except Exception:
        try:
            import xbmc
            return xbmc.translatePath('special://profile/')
        except Exception:
            return os.path.join(os.path.dirname(os.path.abspath(__file__)), '_profile_test')


def _cache_path():
    return os.path.join(_home(), 'netprobe', 'net_cache.json')


def _read_cache():
    try:
        with open(_cache_path(), 'r') as f:
            d = json.load(f)
        ip = d.get('ip')
        if ip and (time.time() - float(d.get('ts', 0)) < CACHE_TTL):
            return ip
    except Exception:
        pass
    return None


def _write_cache(ip):
    try:
        p = _cache_path()
        d = os.path.dirname(p)
        if not os.path.isdir(d):
            try:
                os.makedirs(d)
            except Exception:
                pass
        tmp = p + '.tmp'
        with open(tmp, 'w') as f:
            json.dump({'ip': ip, 'ts': time.time()}, f)
        try:
            os.replace(tmp, p)
        except Exception:
            os.rename(tmp, p)
    except Exception:
        pass


class SNIConnection(http.client.HTTPSConnection):
    """连 IP，但 TLS SNI / Host / 证书校验都用域名 host。"""

    def __init__(self, ip, sni, **kwargs):
        self._sni = sni
        super(SNIConnection, self).__init__(ip, **kwargs)

    def connect(self):
        sock = socket.create_connection((self.host, self.port), self.timeout)
        if getattr(self, '_tunnel_host', None):
            self.sock = sock
            self._tunnel()
        else:
            self.sock = self._context.wrap_socket(sock, server_hostname=self._sni)


def request_by_ip(ip, host, path, method='GET', body=None, headers=None, timeout=10):
    """用指定 IP 发一次 HTTPS 请求。返回 (code, data_bytes)。异常由调用方捕获。"""
    h = dict(headers or {})
    h['Host'] = host
    ctx = ssl.create_default_context()
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    conn = SNIConnection(ip, host, timeout=timeout)
    conn._context = ctx
    try:
        conn.request(method, path, body=body, headers=h)
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, data
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _probe(ip, host, timeout, out, lock):
    try:
        code, _ = request_by_ip(ip, host, PROBE_PATH, 'GET', None,
                                {'User-Agent': UA}, timeout)
        if code == 200:
            with lock:
                out.append(ip)
    except Exception:
        pass


def probe_best_ip(host, timeout=PROBE_TIMEOUT):
    """并发探测候选池，返回最快返回 200 的 IP；全失败返回 None。"""
    out = []
    lock = threading.Lock()
    threads = []
    for ip in CANDIDATES:
        t = threading.Thread(target=_probe, args=(ip, host, timeout, out, lock))
        t.daemon = True
        threads.append(t)
        t.start()
    deadline = time.time() + timeout + 2
    while time.time() < deadline:
        if out:
            break
        for t in threads:
            t.join(0.1)
    if out:
        best = out[0]
        _write_cache(best)
        return best
    return None


def get_ip(host, force=False):
    """返回可用 CF IP。默认读缓存（无缓存才探测）；force=True 强制重新探测。"""
    if not force:
        cached = _read_cache()
        if cached:
            return cached
    return probe_best_ip(host)
