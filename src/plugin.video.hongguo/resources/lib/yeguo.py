# SPDX-License-Identifier: GPL-3.0-only
"""野果 (yeguo) API client: encrypted envelope, runtime-derived crypto keys.

Ported from provider_yeguo.go / provider_yeguo_client.go, adapted to what the
live site actually does:

* the API base is discovered from the Nuxt payload's ``apiBaseURL`` field
  (currently ``https://www.yeguodj.com/api.php``), and routes are appended as
  *paths* under it (``/api.php/home/contentOptions``), not as query actions;
* every response is an envelope ``{errcode, timestamp, data, sign}`` whose
  ``data`` is base64 + AES-CBC/PKCS7 and whose ``sign`` is verified against a
  key scraped from the site's JavaScript.

The key/iv/sign_key are never hard-coded: they are read from the site itself
and cached for an hour, exactly as the Go client does.
"""
import base64
import hashlib
import json
import re
import threading
import time

# The site's own JS holds the crypto material; these patterns match the shapes
# the Go client looks for (version:"v0", mode:"CBC", padding:"Pkcs7").
# The config values are wrapped in a helper call, e.g. key:t(`2acf...`), where
# ``t`` converts a plain string to '_'-joined character codes.  The wrapper is
# optional so both the wrapped and the bare form are accepted.
_KEY_PATTERNS = (
    ('key', re.compile(r'(?<![\w_])key\s*:\s*(?:\w+\()?\s*[`"\']([^`"\']{1,200})[`"\']')),
    ('iv', re.compile(r'(?<![\w_])iv\s*:\s*(?:\w+\()?\s*[`"\']([^`"\']{1,200})[`"\']')),
    ('sign_key', re.compile(r'sign_key\s*:\s*(?:\w+\()?\s*[`"\']([^`"\']{1,200})[`"\']')),
    ('media_key', re.compile(r'media_key\s*:\s*(?:\w+\()?\s*[`"\']([^`"\']{1,200})[`"\']')),
    ('media_iv', re.compile(r'media_iv\s*:\s*(?:\w+\()?\s*[`"\']([^`"\']{1,200})[`"\']')),
)
_API_BASE = re.compile(r'apiBaseURL')
# The site is a Nuxt app: its JS chunks are listed in <link rel="modulepreload">
# and <script src> tags, not inside the __NUXT_DATA__ payload.
_JS_URL = re.compile(r'(?:src|href)=["\']([^"\']+\.js(?:\?[^"\']*)?)["\']')
_CACHE_TTL = 3600.0
# The site ships its crypto config in a tiny module that looks like this:
#   n={version:`v0`,mode:`CBC`,padding:`Pkcs7`,key:t(`2acf...`),iv:t(`1c29...`),
#      sign_key:t(`5589...`),media_key:t(`f5d9...`),media_iv:t(`97b6...`)}
# so the block is located first and parsed as a whole, which avoids picking up
# unrelated `key:` fields from the AES library itself.
_CONFIG_BLOCK = re.compile(r'version\s*:\s*[`"\']v0[`"\'].{0,600}?\}', re.S)


class YeguoCrypto(object):
    """AES key/iv/sign key scraped from the station, cached for an hour."""

    def __init__(self, fetch, site):
        self.fetch = fetch
        self.site = site
        self._lock = threading.Lock()
        self._at = 0.0
        self._api_base = ''
        self._key = b''
        self._iv = b''
        self._sign_key = b''
        self._media_key = b''
        self._media_iv = b''

    # -- helpers ----------------------------------------------------------
    @staticmethod
    def _bytes(value):
        """Port of yeguoPublicBytes: '_'-joined decimals, else raw ASCII."""
        text = str(value).strip()
        if not text:
            return b''
        if '_' in text:
            parts = text.split('_')
            out = bytearray()
            for part in parts:
                part = part.strip()
                if not part.isdigit() or not 0 <= int(part) <= 255:
                    return b''
                out.append(int(part))
            return bytes(out)
        return text.encode('utf-8')

    def _valid(self):
        return (len(self._key) in (16, 24, 32) and len(self._iv) == 16
                and 1 <= len(self._sign_key) <= 128 and bool(self._api_base))

    # -- discovery --------------------------------------------------------
    def _discover_api_base(self, html):
        """Read apiBaseURL out of the Nuxt payload.

        The payload is a flat JSON array in which an object field stores the
        *index* of its value, e.g. ``[{"apiBaseURL":1},"https://host/api.php"]``.
        It is emitted either as ``<script ...>__NUXT_DATA__ = [...]`` or as the
        text of a ``data-nuxt-data`` script tag, so the array is located by
        scanning from the marker rather than by matching a tag boundary.
        """
        marker = html.find('__NUXT_DATA__')
        if marker < 0:
            return ''
        start = html.find('[', marker)
        if start < 0:
            return ''
        try:
            data, _ = json.JSONDecoder().raw_decode(html[start:])
        except ValueError:
            return ''
        if not isinstance(data, list):
            return ''
        for entry in data:
            if not isinstance(entry, dict) or 'apiBaseURL' not in entry:
                continue
            value = entry['apiBaseURL']
            if isinstance(value, int) and 0 <= value < len(data):
                value = data[value]
            if isinstance(value, str) and value.startswith('http'):
                return value.rstrip('/')
        return ''

    def _scrape(self):
        """Read the API base and crypto material from the live site."""
        html = self.fetch.get_text(self.site + '/', referer=self.site + '/')
        api_base = self._discover_api_base(html)
        key = iv = sign_key = b''
        media_key = media_iv = b''

        # 1. Look for the config block in the page and then in every bundle.
        candidates = [html]
        for url in dict.fromkeys(_JS_URL.findall(html)):
            if url.startswith('http') and self.site.split('//')[1].split('/')[0] not in url:
                continue
            address = url if url.startswith('http') else self.site + (
                '' if url.startswith('/') else '/') + url
            try:
                candidates.append(self.fetch.get_text(address, referer=self.site + '/'))
            except Exception:  # noqa: BLE001 - a missing bundle is not fatal
                continue

        for text in candidates:
            if 'v0' not in text or 'Pkcs7' not in text:
                continue
            block = _CONFIG_BLOCK.search(text)
            if not block:
                continue
            section = block.group(0)
            values = {}
            for name, pattern in _KEY_PATTERNS:
                found = pattern.search(section)
                if found:
                    values[name] = found.group(1)
            key = self._bytes(values.get('key', ''))
            iv = self._bytes(values.get('iv', ''))
            sign_key = self._bytes(values.get('sign_key', ''))
            media_key = self._bytes(values.get('media_key', ''))
            media_iv = self._bytes(values.get('media_iv', ''))
            if key and iv and sign_key:
                break

        with self._lock:
            self._api_base = api_base
            self._key, self._iv, self._sign_key = key, iv, sign_key
            self._media_key, self._media_iv = media_key, media_iv
            self._at = time.monotonic()

    def ready(self):
        with self._lock:
            if self._valid() and time.monotonic() - self._at < _CACHE_TTL:
                return True
        self._scrape()
        with self._lock:
            return self._valid()

    @property
    def api_base(self):
        return self._api_base

    # -- crypto -----------------------------------------------------------
    def _cipher(self):
        from .sources import _aes_cbc_decrypt  # local import avoids a cycle
        return _aes_cbc_decrypt

    def decrypt(self, blob):
        """base64 -> AES-CBC/PKCS7 -> JSON (spaces stand in for '+')."""
        text = str(blob).strip().replace(' ', '+')
        text += '=' * (-len(text) % 4)
        try:
            raw = base64.b64decode(text, validate=False)
        except Exception as exc:  # noqa: BLE001
            raise ValueError('野果响应解码失败') from exc
        decrypt = self._cipher()
        try:
            plain = decrypt(raw, self._key, self._iv)
        except Exception as exc:  # noqa: BLE001
            raise ValueError('野果响应解密失败') from exc
        try:
            return json.loads(plain.decode('utf-8', 'replace'))
        except ValueError as exc:
            raise ValueError('野果响应格式异常') from exc

    def verify(self, envelope):
        """Port of yeguoResponseSignature: SHA256(fields + signKey) -> MD5 hex."""
        if not isinstance(envelope, dict):
            return False
        signature = str(envelope.get('sign') or '').strip().lower()
        if not signature:
            return False
        parts = []
        for name in sorted(envelope):
            if name in ('sign', '_ver'):
                continue
            value = envelope[name]
            if value is None:
                continue
            if name == 'data' and isinstance(value, str):
                value = value.replace(' ', '+')
            parts.append('{}={}'.format(name, value))
        digest = hashlib.sha256('&'.join(parts).encode('utf-8') + self._sign_key).hexdigest()
        expected = hashlib.md5(digest.encode('utf-8')).hexdigest()
        import hmac
        return hmac.compare_digest(expected, signature)
