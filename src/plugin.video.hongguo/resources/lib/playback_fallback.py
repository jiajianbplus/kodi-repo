# SPDX-License-Identifier: GPL-3.0-only
"""红果 fallback playback resolution (port of provider_hongguo_playback.go).

The App's own ``video_model`` endpoint is the primary source, but it is also
the first thing upstream breaks.  The reference client therefore keeps a second,
independent path:

    GET https://djapi.999888456.xyz/api/hongguo/play?id=<base64 reference>

The response may be plain JSON or a ``v2.`` envelope:

    v2.<hex key material>.<base64 ciphertext>

which is AES-128-CBC over the JSON, with the key material recovered through a
byte-mask / rotate/xor chain.  Each returned stream carries a ``spade_a``
content key that has to be unwrapped into the real AES-128 CENC key before
Kodi can play the segment.

Both routines are pure functions and are unit-tested offline.
"""
import base64
import binascii
import json
import struct
from urllib.parse import quote

PLAY_API = 'https://djapi.999888456.xyz/api/hongguo/play'
PLAY_REFERER = 'https://novel.snssdk.com/'

_V2_MASK = (104, 64, 70, 166, 190, 168, 143, 130, 225, 254, 251, 217,
            196, 34, 45, 60, 29, 20, 103, 105)


def _rol8(value, shift):
    value &= 0xff
    shift &= 7
    return ((value << shift) | (value >> ((8 - shift) & 7))) & 0xff


def _b64(data, altchars=None):
    return base64.b64decode(data, altchars=altchars, validate=False)


def decode_base64_strict(value):
    """Standard then unpadded base64, mirroring decodeHongguoBase64."""
    value = (value or '').strip()
    try:
        return base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        pass
    padded = value + '=' * (-len(value) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        return b''


def _aes_cbc_decrypt(key, iv, data):
    from .aes_sw import AES
    return AES.new(key, AES.MODE_CBC, iv=iv).decrypt(data)


def _pkcs7_unpad(data, block=16):
    if not data or len(data) % block:
        raise ValueError('bad block length')
    padding = data[-1]
    if not 1 <= padding <= block or data[-padding:] != bytes((padding,)) * padding:
        raise ValueError('bad padding')
    return data[:-padding]


def decode_playback_response(body):
    """Decrypt a ``v2.`` envelope, or return plain JSON untouched."""
    text = (body or '').strip()
    if not text.startswith('v2.'):
        return text.encode('utf-8')

    parts = text.split('.', 2)
    if len(parts) != 3 or not 4 < len(parts[1]) <= 1028:
        raise ValueError('红果备用接口响应密钥无效')

    try:
        encoded = bytes.fromhex(parts[1][4:])
    except ValueError:
        raise ValueError('红果备用接口响应密钥无效') from None
    if len(encoded) < 32:
        raise ValueError('红果备用接口响应密钥无效')

    material = bytearray(len(encoded))
    for index, current in enumerate(encoded):
        previous = encoded[index - 1] if index else 109
        slot = index % len(_V2_MASK)
        salt = _V2_MASK[slot] ^ ((90 + 13 * slot) & 0xff) ^ 85
        shifted = (current + 215 - 11 * index) & 0xff
        material[index] = previous ^ salt ^ _rol8(shifted, 3)

    ciphertext = decode_base64_strict(parts[2])
    if not ciphertext or len(ciphertext) % 16:
        raise ValueError('红果备用接口加密响应无效')

    plain = _aes_cbc_decrypt(bytes(material[:16]), bytes(material[16:32]), ciphertext)
    return _pkcs7_unpad(plain)


def content_key(spade_a):
    """Unwrap ``spade_a`` into the real 16-byte AES-CENC key."""
    value = (spade_a or '').strip()
    if len(value) > 1024:
        raise ValueError('红果媒体密钥数据过长')
    raw = decode_base64_strict(value)
    if len(raw) < 3:
        raise ValueError('红果媒体密钥编码无效')

    tag_length = (raw[0] ^ raw[1] ^ raw[2]) - 48
    content_length = len(raw) - tag_length - 1
    if tag_length < 1 or content_length < 33 or content_length >= len(raw):
        raise ValueError('红果媒体密钥结构无效')

    seed = raw[len(raw) - tag_length - 2] ^ raw[len(raw) - tag_length - 1]
    tag = bytes(raw[len(raw) - tag_length + i] ^ seed for i in range(tag_length))
    if tag in (b'app_v2', b'web_v2'):
        raise ValueError('红果媒体密钥版本暂不支持')

    decoded = bytearray(content_length)
    previous_even, previous_odd = 250, 85
    for index, current in enumerate(raw[1:1 + content_length]):
        if index % 2 == 0:
            previous = previous_even
            previous_even = current
        else:
            previous = previous_odd
            previous_odd = current
        decoded[index] = ((previous ^ current) - 21 - bin(index).count('1')) & 0xff

    try:
        padding = int(chr(decoded[0]), 36)
    except ValueError:
        raise ValueError('红果媒体密钥内容无效') from None
    if content_length - padding - 1 != 32:
        raise ValueError('红果媒体密钥内容无效')

    key = binascii.unhexlify(bytes(decoded[1:33]).decode('ascii', 'replace'))
    if len(key) != 16:
        raise ValueError('红果媒体密钥不是有效的 AES-128 密钥')
    return key


def build_play_url(series_id, video_id):
    """Build the fallback play URL for one episode."""
    for value in (series_id, video_id):
        if not str(value or '').strip().isdigit():
            raise ValueError('红果播放请求缺少有效的剧集 ID')
    reference = json.dumps({
        'content_type': 1004,
        'from_video_id': '',
        'series_id': str(series_id),
        'vid': str(video_id),
        'video_platform': 3,
    }, separators=(',', ':')).encode('utf-8')
    encoded = base64.b64encode(reference).decode('ascii')
    return '{}?id={}'.format(PLAY_API, quote(encoded, safe=''))


def parse_play_response(text, max_quality=1080):
    """Pick the best playable stream from a fallback response.

    Returns ``{'url', 'key', 'quality', 'headers'}`` or raises ``ValueError``.
    """
    try:
        response = json.loads(text)
    except (TypeError, ValueError):
        raise ValueError('红果备用播放接口返回了无效数据') from None
    if not isinstance(response, dict):
        raise ValueError('红果备用播放接口返回了无效数据')

    for flag in ('parse', 'jx'):
        value = response.get(flag)
        if value in (None, '', 'null', 'false', 0, '0'):
            continue
        raise ValueError('红果备用播放接口没有返回直接媒体地址')

    options = response.get('key_urls')
    if not isinstance(options, list):
        options = []

    # Some deployments answer with a flat {"parse":0,"url":"..."} shape instead
    # of the key_urls array.  An empty url means "this series is not carried
    # here", which is not an error in our parsing.
    if not options:
        flat = str(response.get('url') or '').strip()
        if flat.startswith(('http://', 'https://')) and len(flat) <= 8192:
            return {'url': flat, 'key': None, 'quality': 0,
                    'headers': {'Referer': PLAY_REFERER}}
        raise ValueError('红果备用播放接口未返回该集可用的媒体和密钥，请稍后重试')

    best = None
    best_quality = -1
    last_error = None
    for option in options:
        if not isinstance(option, dict):
            continue
        media_url = str(option.get('src') or '').strip()
        if not media_url.startswith(('http://', 'https://')) or len(media_url) > 8192:
            continue
        key_id = str(option.get('kid') or '').strip()
        try:
            if len(binascii.unhexlify(key_id)) != 16:
                last_error = ValueError('红果媒体密钥标识无效')
                continue
        except (binascii.Error, ValueError):
            last_error = ValueError('红果媒体密钥标识无效')
            continue
        try:
            key = content_key(option.get('spade_a'))
        except ValueError as error:
            last_error = error
            continue
        digits = ''.join(c for c in str(option.get('name') or '') if c.isdigit())
        quality = int(digits) if digits else 0
        if best is None or quality > best_quality:
            best = {'url': media_url, 'key': key, 'quality': quality,
                    'headers': {'Referer': PLAY_REFERER}}
            best_quality = quality

    if best is None:
        if last_error is not None:
            raise last_error
        raise ValueError('红果备用播放接口未返回该集可用的媒体和密钥，请稍后重试')
    if best['quality'] > max_quality:
        best['quality_note'] = '（兼容资源）'
    return best
