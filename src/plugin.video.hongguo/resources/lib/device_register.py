# SPDX-License-Identifier: GPL-3.0-only
"""红果 anonymous device registration (port of tsukiyo-zero/hongguoTV DeviceRegister.kt).

The playback model API (``video_tab/multi_video_model`` and ``novel/player``)
only answers registered devices: an unregistered request returns an empty 200
body (or business code ``101000`` / ``110001``), exactly the "红果服务返回空响应"
symptom.  The fix is to register a fresh anonymous device against the official
字节 日志 service and reuse the ``device_id`` / ``install_id`` / cookies it
returns.

The registration request is *not* signed.  Its body is ``ttEncrypt(gzip(JSON))``
— a binary blob, not base64 text — posted to::

    POST https://log5-applog-lf.fqnovel.com/service/2/device_register/
         ?tt_data=a&cronet_version=...&ttnet_version=...&use_store_region_cookie=1

The response carries ``device_id`` / ``install_id`` and Set-Cookie headers
(``install_id`` / ``ttreq`` / ``store-region`` / ``store-region-src``) that must
be replayed on every playback request.  See the upstream ``DeviceRegister.kt``
docstring for the full rationale and the three gotchas (binary body, optional
brotli, no signing headers).
"""
import base64
import gzip
import hashlib
import json
import os
import time
import uuid

# --- protocol constants (mirror DeviceRegister.kt) --------------------------
REGISTER_HOST = 'https://log5-applog-lf.fqnovel.com'
REGISTER_PATH = '/service/2/device_register/'
REGISTER_QUERY = ('?tt_data=a&cronet_version=8d40f833_2026-03-03'
                  '&ttnet_version=4.2.243.31-douyin&use_store_region_cookie=1')
REGISTER_URL = REGISTER_HOST + REGISTER_PATH + REGISTER_QUERY

# ttEncrypt fixed magic prefix and KDF salt (same constant MediaCrypto uses).
_TT_MAGIC = bytes([0x74, 0x63, 0x05, 0x10, 0x00, 0x00])
_TT_KDF_SALT = bytes.fromhex(
    '4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524f49baf7f08'
    'e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58')

# Cookies the playback endpoints require us to replay.
_COOKIE_NAMES = ('install_id', 'ttreq', 'store-region', 'store-region-src', 'ttwid')

ROTATIONS = 3
REGISTER_PAUSE = 600.0

REGISTER_HEADER = {
    'display_name': '红果免费短剧', 'aid': 8662, 'app_version': '7.3.5.32',
    'version_code': 73532, 'manifest_version_code': 73532,
    'update_version_code': 73532, 'channel': 'update_64',
    'package': 'com.phoenix.read', 'app_language': 'zh', 'os': 'Android',
    'os_version': '16', 'os_api': 36, 'device_model': '25053RT47C',
    'device_brand': 'Redmi', 'device_manufacturer': 'Xiaomi',
    'cpu_abi': 'arm64-v8a', 'density_dpi': 520, 'display_density': 'xxhdpi',
    'resolution': '2772x1280', 'language': 'zh', 'timezone': 8,
    'access': 'wifi', 'region': 'CN', 'tz_name': 'Asia/Shanghai',
    'tz_offset': 28800, 'sim_region': 'cn', 'device_platform': 'android',
    'not_request_sender': 0, 'is_system_app': 0, 'sdk_flavor': 'china',
    'rom': 'OS2.0', 'rom_version': 'BP2A.250605.031.A3',
}

REGISTER_UA = ('com.phoenix.read/73532 (Linux; U; Android 16; zh_CN; 25053RT47C; '
               'Build/BP2A.250605.031.A3; Cronet/TTNetVersion:04657795 2026-01-23 '
               'QuicVersion:c67e9834 2025-09-08)')


def _hex(n):
    return os.urandom(n // 2).hex()


def _uuid_like():
    return str(uuid.uuid4()).upper()


def random_device_id():
    """A plausible 19-digit device id, used before registration succeeds."""
    value = 1_000_000_000_000_000_000 + int.from_bytes(os.urandom(8), 'big') \
        % 8_000_000_000_000_000_000
    return str(value)


def _numeric(value):
    value = str(value or '').strip()
    return value if value.isdigit() and value != '0' else ''


def tt_encrypt(data):
    """ttEncrypt: MAGIC || rnd[32] || AES-128-CBC(key, PKCS7(SHA512(data)||data)).

    key = SHA512(SHA512(rnd) || KDF_SALT) first 32 bytes, used as
    AES-128 key (16) + CBC IV (16).
    """
    rnd = os.urandom(32)
    derived = hashlib.sha512(hashlib.sha512(rnd).digest() + _TT_KDF_SALT).digest()
    body = hashlib.sha512(data).digest() + data
    pad = 16 - (len(body) % 16)
    padded = body + bytes((pad,)) * pad
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        enc = Cipher(algorithms.AES(derived[:16]),
                     modes.CBC(derived[16:32])).encryptor()
        encrypted = enc.update(padded) + enc.finalize()
    except ImportError:
        # CoreELEC / lean Kodi images ship without `cryptography`; fall back to
        # the bundled pure-Python AES so registration works offline.
        from .aes_sw import AES
        encrypted = AES.new(derived[:16], AES.MODE_CBC, iv=derived[16:32]).encrypt(padded)
    return _TT_MAGIC + rnd + encrypted


def _cookies_from(headers):
    """Extract the replayable cookies from a Set-Cookie header list."""
    cookies = {}
    values = headers.get_all('Set-Cookie') if hasattr(headers, 'get_all') else None
    if not values:
        values = headers.get('Set-Cookie')
        values = [values] if values else []
    for header in values:
        first = header.split(';')[0].strip()
        if '=' not in first:
            continue
        name, value = first.split('=', 1)
        name, value = name.strip(), value.strip()
        if name and value and name in _COOKIE_NAMES:
            cookies[name] = value
    return cookies


class DeviceRegistry:
    """Holds the current device pair + playback cookies and registers on demand."""

    def __init__(self, fetch=None, store=None, clock=None):
        self._fetch = fetch
        self._store = store
        self._clock = clock or time.time
        self._paused_until = 0.0
        self.device_id = ''
        self.install_id = ''
        self.cdid = ''
        self.cookies = {}
        self.registered = False
        self._load()

    # --- persistence ---------------------------------------------------
    def _load(self):
        if not self._store:
            return
        try:
            saved = self._store.load()
        except Exception:
            saved = None
        if not isinstance(saved, dict):
            return
        device_id = _numeric(saved.get('device_id'))
        install_id = _numeric(saved.get('install_id'))
        if device_id and install_id:
            self.device_id, self.install_id = device_id, install_id
            cdid = str(saved.get('cdid') or '')
            # The v5 playback envelope binds the identity to the *registered*
            # cdid.  A record written before cdid was persisted cannot be
            # replayed, so drop the registered flag and register fresh.
            self.registered = bool(saved.get('registered')) and bool(cdid)
            if cdid:
                self.cdid = cdid
            cookies = saved.get('cookies')
            if isinstance(cookies, dict):
                self.cookies = {k: str(v) for k, v in cookies.items()
                                if k in _COOKIE_NAMES}

    def _save(self):
        if not self._store:
            return
        try:
            self._store.save({
                'device_id': self.device_id,
                'install_id': self.install_id,
                'cdid': self.cdid,
                'registered': self.registered,
                'cookies': self.cookies,
            })
        except Exception:
            pass

    # --- public API ----------------------------------------------------
    def ensure(self, rejected=''):
        """Make sure a usable device pair + cookies are loaded.

        ``rejected`` is the device id upstream just refused.  When it matches
        the current one a fresh registration is attempted (bounded).
        """
        if not self.device_id or not self.install_id:
            # Provisional id: usable immediately if registration is unavailable.
            self.device_id = self.device_id or random_device_id()
            self.install_id = self.device_id
        if not self.cdid:
            self.cdid = _uuid_like()

        needs_register = (not self.registered) or (
            rejected and rejected == self.device_id)
        if not needs_register:
            self._save()
            return
        if self._clock() < self._paused_until:
            self._save()
            return

        for _ in range(ROTATIONS):
            result = self._register()
            if result:
                self.device_id, self.install_id = result[0], result[1]
                self.cdid = result[3] or self.cdid or _uuid_like()
                self.cookies = result[2] or {}
                self.registered = True
                self._save()
                return
        self._paused_until = self._clock() + REGISTER_PAUSE
        self._save()

    def cookie_header(self):
        """The ``Cookie`` string to replay on playback requests."""
        return '; '.join('{}={}'.format(k, v) for k, v in self.cookies.items())

    def _register(self):
        if self._fetch is None:
            return None
        header = dict(REGISTER_HEADER)
        header['openudid'] = _hex(16)
        header['clientudid'] = _uuid_like()
        header['cdid'] = _uuid_like()
        payload = {
            'magic_tag': 'ss_app_log',
            'header': header,
            '_gen_time': int(self._clock() * 1000),
        }
        raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
        body = tt_encrypt(gzip.compress(raw, 6))
        register_headers = {
            'Content-Type': 'application/octet-stream;tt-data=a',
            'log-encode-type': 'gzip',
            'x-ss-dp': '8662',
            'x-neptune': '-8|50:51:59:30:40:47:49:39',
            'x-ss-stub': hashlib.md5(body).hexdigest().upper(),
            'User-Agent': REGISTER_UA,
            'Accept-Encoding': 'identity',
        }
        try:
            text, headers = self._fetch(REGISTER_URL, register_headers, body)
        except Exception:
            return None
        try:
            result = json.loads(text)
        except (TypeError, ValueError):
            return None
        if not isinstance(result, dict):
            return None
        device_id = _numeric(result.get('device_id_str') or result.get('device_id'))
        install_id = _numeric(result.get('install_id_str') or result.get('install_id'))
        if not device_id or not install_id:
            return None
        cookies = _cookies_from(headers)
        return device_id, install_id, cookies, header['cdid']
