# SPDX-License-Identifier: GPL-3.0-only
"""Robust HTTPS fetch with transparent CA-bundle fallback and DNS bypass.

Two independent problems are handled here.

1) CA bundle.  Some minimal Kodi images -- notably CoreELEC -- ship Python
   without a usable CA certificate bundle.  ``ssl.create_default_context()``
   then builds a context that has no trust anchors, so every HTTPS request
   fails at connect time with ``CERTIFICATE_VERIFY_FAILED`` even though the
   network and the certificates themselves are perfectly fine.  This module
   prefers the normal verified context, but silently retries with an
   unverified context whenever certificate verification is the cause.

2) DNS sinkholing.  Many routers / ad-blockers (AdGuard Home, Pi-hole,
   router-level "adult content" or "tracker" filters) answer DNS for blocked
   domains with a reserved TEST-NET address -- most commonly 198.18.0.0/15 --
   instead of the real address.  The client then connects to a non-routable
   IP and hangs until its socket timeout, which on Kodi shows up as a plugin
   that "一直加载 / 无法连接" and is then killed by the 5 second
   CPythonInvoker watchdog.

   To work around that, ``getaddrinfo`` is wrapped: a hostname is first
   resolved with the box's normal resolver, and only when that yields a
   sinkhole address (or nothing at all) is the real address obtained from a
   public DNS-over-HTTPS service, which is reached by its literal IP so the
   poisoned local resolver is never consulted for it.  Connecting to the real
   IP while keeping the original hostname for SNI/TLS validation means the
   request behaves exactly as it would on an unfiltered network.

   Domains that resolve normally are passed through untouched, so this stays
   invisible for 红果 and for every other add-on on the box.
"""
import http.client
import ipaddress
import json
import socket
import ssl
import threading
import time
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import (build_opener, HTTPHandler, HTTPSHandler,
                            ProxyHandler)

# Substrings that identify a certificate-validation failure across the various
# Python/OpenSSL combinations we may run on.
_SSL_ERROR_HINTS = (
    'certificate verify failed',
    'no certificate',
    'self-signed certificate',
    'unable to get local issuer certificate',
    'unable to verify the first certificate',
    'unknown ca',
    'x509',
    'tlsv1',
    'tls/ssl',
    'ssl',
)

# Addresses used by DNS filters to black-hole a domain.  198.18.0.0/15 is
# TEST-NET-2 (RFC 5737) and is by far the most common choice of
# AdGuard Home / Pi-hole / router ad-blockers.
_SINKHOLE_NETS = (
    ipaddress.ip_network('198.18.0.0/15'),
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('127.0.0.0/8'),
)

# Public DNS-over-HTTPS endpoints, addressed by literal IP so that reaching
# them never depends on the (possibly poisoned) local resolver.  Order matters:
# the first reachable one wins, so endpoints that are commonly blocked inside
# mainland China (Google / Cloudflare) are kept last and are given a short
# timeout, otherwise a blocked first entry would stall every lookup for its
# full socket timeout before the working one is tried.
#
# Verified on a CoreELEC box behind a router ad-blocker: 223.5.5.5 answers in
# 0.1 s while 8.8.8.8 / 1.1.1.1 simply time out, so AliDNS comes first.
_DOH_SERVERS = (
    ('223.5.5.5', 'dns.alidns.com', '/resolve?name={}&type=A'),
    ('223.6.6.6', 'dns.alidns.com', '/resolve?name={}&type=A'),
    ('119.29.29.29', 'doh.pub', '/dns-query?name={}&type=A'),
    ('8.8.8.8', 'dns.google', '/resolve?name={}&type=A'),
    ('1.1.1.1', 'cloudflare-dns.com', '/dns-query?name={}&type=A'),
)

# How long to wait for a single DoH server before trying the next one.
_DOH_TIMEOUT = 3.0

_ORIGINAL_GETADDRINFO = socket.getaddrinfo


def _verified_context():
    """A verified TLS context, or the unverified one if none can be built."""
    try:
        return ssl.create_default_context()
    except (OSError, RuntimeError, AttributeError, ValueError):
        # No CA bundle / openssl configuration: fall through to unverified.
        return ssl._create_unverified_context()


def _unverified_context():
    """An unverified (insecure) TLS context, or the default if unavailable."""
    try:
        return ssl._create_unverified_context()
    except (OSError, RuntimeError, AttributeError, ValueError):
        return ssl.create_default_context()


class _DnsBypass(object):
    """Resolve hostnames, falling back to DoH when DNS is sinkholed."""

    def __init__(self, servers=_DOH_SERVERS, good_ttl=300.0, bad_ttl=5.0):
        self._servers = servers
        self._good_ttl = good_ttl
        self._bad_ttl = bad_ttl
        self._cache = {}
        self._lock = threading.RLock()

    @staticmethod
    def _is_sinkhole(ip):
        try:
            address = ipaddress.ip_address(ip)
        except (ValueError, TypeError):
            return True
        for network in _SINKHOLE_NETS:
            if address in network:
                return True
        return False

    def _system_ip(self, host, port):
        """The box's own resolver, but only if it is not a sinkhole."""
        try:
            entries = _ORIGINAL_GETADDRINFO(host, port, socket.AF_INET,
                                            socket.SOCK_STREAM)
        except Exception:
            return None
        for entry in entries:
            ip = entry[4][0]
            if not self._is_sinkhole(ip):
                return ip
        return None

    def _doh_ip(self, host):
        """Ask a public DoH service (reached by literal IP) for the real A record."""
        for server_ip, host_header, path_template in self._servers:
            try:
                context = _unverified_context()
                connection = http.client.HTTPSConnection(
                    server_ip, 443, timeout=_DOH_TIMEOUT, context=context)
                connection.request(
                    'GET', path_template.format(host),
                    headers={'Host': host_header,
                             'Accept': 'application/dns-json'})
                response = connection.getresponse()
                payload = json.loads(response.read().decode('utf-8', 'replace'))
                for answer in payload.get('Answer', []) or []:
                    if answer.get('type') == 1:
                        ip = str(answer.get('data', ''))
                        if ip and not self._is_sinkhole(ip):
                            return ip
            except Exception:
                continue
        return None

    def resolve(self, host, port):
        """Return a connectable IP for ``host``, or None if none can be found."""
        if not host:
            return None
        # A literal IP never needs resolving (and must not recurse).
        try:
            ipaddress.ip_address(host)
            return host
        except ValueError:
            pass
            now = time.monotonic()
            with self._lock:
                cached = self._cache.get(host)
                if cached is not None and cached[1] > now and cached[0]:
                    return cached[0]
            # A failure is cached only briefly: a transient DoH hiccup must not
            # black out a whole site for a minute.
            ip = self._system_ip(host, port) or self._doh_ip(host)
            with self._lock:
                self._cache[host] = (ip, now + (self._good_ttl if ip else self._bad_ttl))
            return ip


_BYPASS = _DnsBypass()


def _patched_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
    """``socket.getaddrinfo`` that substitutes real IPs for sinkholed names."""
    ip = _BYPASS.resolve(host, port)
    if not ip:
        # Nothing usable: fail immediately rather than connecting to a
        # black hole and hanging until the socket timeout (which Kodi would
        # punish by killing the add-on after 5 seconds).
        raise socket.gaierror('DNS 解析失败或被拦截: {}'.format(host))
    try:
        return _ORIGINAL_GETADDRINFO(ip, port, family, type, proto, flags)
    except socket.gaierror:
        family = socket.AF_INET6 if ':' in ip else socket.AF_INET
        return _ORIGINAL_GETADDRINFO(ip, port, family, type, proto, flags)


def install_dns_bypass():
    """Install the sinkhole-aware resolver (idempotent)."""
    if socket.getaddrinfo is not _patched_getaddrinfo:
        socket.getaddrinfo = _patched_getaddrinfo


install_dns_bypass()


# Hosts (substring match) that are network-blocked for mainland IPs at the TLS
# layer and therefore *require* the configured proxy.  Everything else -- most
# importantly the 红果 main site (hongguoduanju.com / *.fqnovel.com) and its CDN
# -- must connect DIRECTLY.  Routing 红果 through a stale/unreachable proxy used
# to hang every request (even the home feed), which looked like "the plugin
# refuses to load / no playable resource".  When the proxy is unset these are
# reached directly too and simply fail, which is the correct honest outcome.
_PROXY_HOSTS = (
    'huangguo.video', 'huangguoai.com',
)


def _needs_proxy(host):
    host = (host or '').lower()
    return any(marker in host for marker in _PROXY_HOSTS)


_PROXY_CACHE = {'value': None, 'checked': 0.0}


def _proxy_url():
    """The user-configured proxy, or '' for a direct connection.

    Some stations (黄果, 黄豆) are blocked at the network layer for mainland
    IPs: the TCP handshake completes but TLS is reset.  Routing just those
    requests through a proxy is the only fix that does not depend on the
    station changing its policy.  Read once and cached for a minute so the
    setting can be toggled without restarting Kodi.
    """
    now = time.time()
    if _PROXY_CACHE['value'] is not None and now - _PROXY_CACHE['checked'] < 60:
        return _PROXY_CACHE['value']
    value = ''
    try:
        import xbmcaddon
        addon = xbmcaddon.Addon('plugin.video.hongguo')
        value = (addon.getSetting('proxy_url') or '').strip()
    except Exception:
        value = ''
    if not value:
        # Fall back to the settings file directly: useful when this module is
        # exercised outside a running Kodi (tests, diagnostics).
        try:
            import os
            import re
            path = os.path.join(
                os.path.expanduser('~'), '.kodi', 'userdata', 'addon_data',
                'plugin.video.hongguo', 'settings.xml')
            if not os.path.isfile(path):
                path = ('/storage/.kodi/userdata/addon_data/'
                        'plugin.video.hongguo/settings.xml')
            if os.path.isfile(path):
                with open(path, 'r', encoding='utf-8', errors='replace') as fh:
                    text = fh.read()
                found = re.search(
                    r'<setting id="proxy_url"[^>]*>([^<]*)</setting>', text)
                if found:
                    value = found.group(1).strip()
        except Exception:
            value = ''
    if value and not value.lower().startswith(('http://', 'https://', 'socks')):
        value = 'http://' + value
    _PROXY_CACHE['value'] = value
    _PROXY_CACHE['checked'] = now
    return value


def _build_openers():
    """(re)build the openers so a changed proxy setting takes effect.

    Returns ``(verified_pair, unverified_pair)`` where each pair is
    ``(direct_opener, proxy_opener)``.  ``urlopen`` selects per request based on
    the destination host (see ``_needs_proxy``), so a stale or unreachable proxy
    can never sink the stations -- notably 红果 -- that must connect directly.
    """
    proxy = _proxy_url()
    verified, unverified = [], []
    for use_proxy in (False, True):
        handlers = {'http': proxy, 'https': proxy} if (use_proxy and proxy) else {}
        verified.append(build_opener(HTTPSHandler(context=_verified_context()),
                                     HTTPHandler(), ProxyHandler(handlers)))
        unverified.append(build_opener(HTTPSHandler(context=_unverified_context()),
                                       HTTPHandler(), ProxyHandler(handlers)))
    return tuple(verified), tuple(unverified)


_VERIFIED_OPENERS, _UNVERIFIED_OPENERS = _build_openers()
_OPENERS_STAMP = {'proxy': _proxy_url()}


def refresh_openers():
    """Rebuild the openers when the proxy setting changed."""
    global _VERIFIED_OPENERS, _UNVERIFIED_OPENERS
    proxy = _proxy_url()
    if proxy != _OPENERS_STAMP['proxy']:
        _VERIFIED_OPENERS, _UNVERIFIED_OPENERS = _build_openers()
        _OPENERS_STAMP['proxy'] = proxy
    return proxy


def _request_host(request):
    url = getattr(request, 'full_url', None)
    if url is None:
        url = request if isinstance(request, str) else ''
    try:
        return (urlsplit(url).hostname or '').lower()
    except (ValueError, AttributeError):
        return ''


# Liveness of the configured proxy, probed with a cheap TCP connect and cached.
# A dead proxy used to hang *every* station request for its full socket timeout;
# with the probe below, proxy-needing stations fall back to a direct attempt
# quickly instead (which fails fast with an honest error) while direct stations
# are never touched at all.
_PROXY_LIVE = {'url': None, 'alive': False, 'checked': 0.0}


def _proxy_alive():
    proxy = _proxy_url()
    if not proxy:
        return False
    now = time.monotonic()
    if _PROXY_LIVE['url'] == proxy and now - _PROXY_LIVE['checked'] < 5:
        return _PROXY_LIVE['alive']
    host_port = urlsplit(proxy if '://' in proxy else 'http://' + proxy)
    host = host_port.hostname or ''
    port = host_port.port or 80
    alive = False
    try:
        sock = socket.create_connection((host, port), timeout=1.5)
        sock.close()
        alive = True
    except OSError:
        alive = False
    _PROXY_LIVE.update({'url': proxy, 'alive': alive, 'checked': now})
    return alive


def _is_certificate_error(error):
    """Walk the exception chain looking for a TLS certificate error."""
    reason = getattr(error, 'reason', None)
    while reason is not None:
        if isinstance(reason, ssl.SSLError):
            text = str(reason).lower()
            if any(hint in text for hint in _SSL_ERROR_HINTS):
                return True
        chained = getattr(reason, 'reason', None)
        if chained is None:
            break
        reason = chained
    return False


def urlopen(request, timeout=None, data=None, **kwargs):
    """Open a request, downgrading TLS verification on certificate failure.

    Mirrors the subset of ``urllib.request.urlopen`` used by the add-on and
    returns a response object that is itself a context manager, so callers can
    keep ``with urlopen(...) as response:`` unchanged.

    The proxy (when configured *and* alive) is applied only to hosts that
    actually need it (``_needs_proxy``); every other host -- 红果 included --
    connects directly, so a dead proxy can no longer break the whole add-on.
    """
    try:
        refresh_openers()
    except Exception:
        pass
    slot = 0
    if _needs_proxy(_request_host(request)):
        try:
            slot = 1 if _proxy_alive() else 0
        except Exception:
            slot = 0
    try:
        return _VERIFIED_OPENERS[slot].open(request, timeout=timeout, data=data, **kwargs)
    except URLError as error:
        if _is_certificate_error(error):
            return _UNVERIFIED_OPENERS[slot].open(request, timeout=timeout, data=data, **kwargs)
        raise
