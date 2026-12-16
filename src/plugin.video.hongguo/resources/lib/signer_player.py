# SPDX-License-Identifier: GPL-3.0-only
"""Player-request signing for the 红果 App endpoints (protocol 0.2.78+).

The old :mod:`signer` module signed every request with the *web* scheme, where
``x-argus`` was nothing more than a base64-wrapped timestamp.  Upstream started
validating the App player signature in 2026-10 and answers requests that carry
the placeholder headers with an opaque business code (``110001``) or a
completely empty 200 body.

This module ports the real scheme, matching ``provider_hongguo_player_sign.go``
from the reference Go client:

    X-Khronos        decimal unix seconds
    X-Gorgon         hex(8404 + 4-byte nonce + 20-byte rolling payload)
    X-SS-STUB        uppercase MD5 of the request body
    X-Argus          SM3/AES-CBC envelope around a protobuf message
    X-Ladon          MD5-seeded 34-round Feistel over "ts-auth-aid"
    X-SS-Req-Ticket  decimal unix milliseconds

Everything is local; no network access happens here.  Never log the resulting
header values, they are request authentication material.
"""
import base64
import hashlib
import struct
import time

from .signer import sm3

MASK32 = 0xffffffff
MASK64 = 0xffffffffffffffff

# --- protocol constants (mirror provider_hongguo_player_sign.go) -----------
# The App identifies itself as 红果免费短剧 7.3.5.32 (version_code 73532).
APP_VERSION_NAME = '7.3.5.32'
APP_VERSION_CODE = 73532
APP_AID = '8662'
# 授权号 used by the App player signature.  Upstream rotates it together with
# the device registration; see :mod:`device_register`.
AUTH_ID = '1611921764'
SDK_VERSION_TAG = 'v04.07.01-ml-android'

_ARGUS_KEY = bytes.fromhex(
    'ac1adaae95a7af94a5114ab3b3a97dd80050aa0a39314c40528caec95256c28c')
_GORGON_KEY = bytes((0x44, 0xb9, 0xb9, 0xd9, 0xa4, 0xae, 0xf9, 0xfc,
                     0xa4, 0x93, 0xaa, 0x75, 0x7c, 0xa3, 0xc2, 0xc4,
                     0xa4, 0x96, 0x93, 0x8f))
_ARGUS_XOR = (0xd0, 0x4f, 0xfd, 0xff, 0xd0, 0x4f, 0xfd, 0xff)
_ARGUS_CONTAINER = (0xa6, 0xe7, 0x83, 0xee, 0x70, 0x01, 0x10, 0x09, 0x18)


def _md5(data):
    try:
        return hashlib.md5(data, usedforsecurity=False).digest()
    except TypeError:  # Python 3.8
        return hashlib.md5(data).digest()


def _rol8(value, shift):
    value &= 0xff
    shift &= 7
    return ((value << shift) | (value >> ((8 - shift) & 7))) & 0xff


def _ror8(value, shift):
    return _rol8(value, -shift)


def _ror64(value, shift):
    value &= MASK64
    shift &= 63
    return ((value >> shift) | (value << ((64 - shift) & 63))) & MASK64


def _rol64(value, shift):
    return _ror64(value, -shift)


def _reverse8(value):
    return int('{:08b}'.format(value & 0xff)[::-1], 2)


def _le32(value):
    return struct.pack('<I', value & MASK32)


def _le64(value):
    return struct.pack('<Q', value & MASK64)


def _uvarint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _proto_varint(message, field, value):
    return message + _uvarint(field << 3) + _uvarint(value & MASK64)


def _proto_bytes(message, field, value):
    value = value or b''
    return message + _uvarint((field << 3) | 2) + _uvarint(len(value)) + value


def _pad(data):
    """PKCS#7-style pad to a 16-byte boundary (always adds 1..16 bytes)."""
    padding = 16 - len(data) % 16
    return data + bytes((padding,)) * padding


def _aes_cbc(key, iv, data):
    """AES-CBC encryption via the add-on's pure-Python AES (no external deps)."""
    from .aes_sw import AES
    return AES.new(key, AES.MODE_CBC, iv=iv).encrypt(data)


# --- X-Argus ---------------------------------------------------------------

def argus(query, body, timestamp, device_id, nonce):
    """Build the X-Argus header value.

    ``query``   raw query string as sent on the wire (no leading '?')
    ``body``    request body bytes, or None for GET
    ``nonce``   at least 10 random bytes
    """
    nonce = bytes(nonce)

    if body is not None:
        stub = _md5(body)
        body_hash = sm3(stub)
    else:
        body_hash = sm3(bytes(16))
    query_hash = sm3(query.encode('utf-8'))

    counters = b''
    counters = _proto_varint(counters, 1, 1)
    counters = _proto_varint(counters, 2, 1)
    counters = _proto_varint(counters, 3, 1)
    counters = _proto_varint(counters, 7, 3348294860)

    environment = _proto_bytes(b'', 1, b'25053RT47C')
    environment = _proto_bytes(environment, 2, b'16')
    environment = _proto_bytes(environment, 3, b'update_64')
    environment = _proto_varint(environment, 4, 2147483648)

    message = _proto_varint(b'', 1, 0x20200929 * 2)
    message = _proto_varint(message, 2, 2)
    message = _proto_varint(
        message, 3, struct.unpack('<I', nonce[6:10])[0] & 0x7fffffff)
    message = _proto_bytes(message, 4, APP_AID.encode('ascii'))
    message = _proto_bytes(message, 5, device_id.encode('utf-8'))
    message = _proto_bytes(message, 6, AUTH_ID.encode('ascii'))
    message = _proto_bytes(message, 7, APP_VERSION_NAME.encode('ascii'))
    message = _proto_bytes(message, 8, SDK_VERSION_TAG.encode('ascii'))
    message = _proto_varint(message, 9, 135135744)
    message = _proto_bytes(message, 10, bytes(8))
    message = _proto_varint(message, 11, 0)
    message = _proto_varint(message, 12, timestamp * 2)
    message = _proto_bytes(message, 13, body_hash[:6])
    message = _proto_bytes(message, 14, query_hash[:6])
    message = _proto_bytes(message, 15, counters)
    message = _proto_bytes(message, 16, b'')
    message = _proto_bytes(message, 20, b'none')
    message = _proto_varint(message, 21, 738)
    message = _proto_bytes(message, 23, environment)
    message = _proto_varint(message, 25, 2)

    data = bytearray(_pad(bytes(message)))

    seed = _ARGUS_KEY + b'\x3c\xcc\x56\x7b' + _ARGUS_KEY
    derived = sm3(seed)

    rounds = [struct.unpack('<Q', derived[i * 8:i * 8 + 8])[0] for i in range(4)]
    rounds.extend([0] * 68)
    for i in range(4, 72):
        mixed = _ror64(rounds[i - 1], 3) ^ rounds[i - 3]
        mixed ^= _ror64(mixed, 1)
        rounds[i] = ((~rounds[i - 4] & MASK64) ^ mixed
                     ^ ((0x3dc94c3a046d678b >> ((i - 4) % 62)) & 1) ^ 3) & MASK64

    for offset in range(0, len(data), 16):
        left, right = struct.unpack('<2Q', bytes(data[offset:offset + 16]))
        for rnd in rounds:
            left, right = right, (left
                                  ^ ((_rol64(right, 1) & _rol64(right, 8)) & MASK64)
                                  ^ _rol64(right, 2)
                                  ^ rnd) & MASK64
        data[offset:offset + 8] = _le64(left)
        data[offset + 8:offset + 16] = _le64(right)

    for i in range(len(data)):
        data[i] ^= _ARGUS_XOR[i % 8]

    data = bytearray(_ARGUS_XOR) + data
    data.reverse()

    container = bytearray(_ARGUS_CONTAINER) + data
    container = bytearray(_pad(bytes(container) + b'\x56\x7b'))

    aes_key = _md5(_ARGUS_KEY[:16])
    iv = _md5(_ARGUS_KEY[16:])
    encrypted = _aes_cbc(aes_key, iv, bytes(container))

    return base64.b64encode(b'\x3c\xcc' + encrypted).decode('ascii')


# --- X-Ladon ---------------------------------------------------------------

def ladon(aid, timestamp, prefix):
    """Build the X-Ladon header value; ``prefix`` is 4 random bytes."""
    prefix = bytes(prefix)
    digest = _md5(prefix + aid.encode('ascii')).hex().encode('ascii')

    left = struct.unpack('<Q', digest[0:8])[0]
    right = struct.unpack('<Q', digest[8:16])[0]
    queue = [struct.unpack('<Q', digest[16:24])[0],
             struct.unpack('<Q', digest[24:32])[0]]

    keys = []
    for i in range(34):
        keys.append(left)
        mixed = ((_ror64(right, 8) + left) & MASK64) ^ i
        queue.append(mixed)
        left = (mixed ^ _rol64(left, 3)) & MASK64
        right = queue.pop(0)

    payload = '{}-{}-{}'.format(timestamp, AUTH_ID, aid).encode('ascii')
    data = bytearray(_pad(payload))
    for offset in range(0, len(data), 16):
        lft, rgt = struct.unpack('<2Q', bytes(data[offset:offset + 16]))
        for key in keys:
            rgt = (key ^ ((lft + _ror64(rgt, 8)) & MASK64)) & MASK64
            lft = (rgt ^ _rol64(lft, 3)) & MASK64
        data[offset:offset + 8] = _le64(lft)
        data[offset + 8:offset + 16] = _le64(rgt)

    return base64.b64encode(prefix + bytes(data)).decode('ascii')


# --- X-Gorgon --------------------------------------------------------------

def gorgon(query, body, timestamp):
    """Build the X-Gorgon header value (hex, no 0x prefix)."""
    payload = bytearray(20)
    payload[0:4] = _md5(query.encode('utf-8'))[:4]
    if body is not None:
        payload[4:8] = _md5(body)[:4]
    payload[12:16] = bytes((0, 6, 11, 28))
    payload[16:20] = struct.pack('>I', timestamp & MASK32)

    for i in range(20):
        payload[i] ^= _GORGON_KEY[i]
    for i in range(20):
        mixed = _rol8(payload[i], 4) ^ payload[(i + 1) % 20]
        payload[i] = _reverse8(mixed) ^ 0xff ^ 20

    signature = bytes((0x84, 0x04, 0x40, 0x1c, 0, 0)) + bytes(payload)
    return signature.hex()


def body_stub(body):
    """Uppercase MD5 of the body, as required by the X-SS-STUB header."""
    return _md5(body).hex().upper() if body is not None else ''


def sign_headers(query, body, device_id, timestamp=None, nonce=None):
    """Return the complete App player signature header set.

    ``query`` must be the exact raw query string placed in the URL.
    """
    import os as _os
    if timestamp is None:
        timestamp = int(time.time())
    if nonce is None:
        nonce = _os.urandom(11)

    headers = {
        'X-Khronos': str(timestamp),
        'X-Gorgon': gorgon(query, body, timestamp),
        'X-SS-Req-Ticket': str(int(time.time() * 1000)),
        'X-Argus': argus(query, body, timestamp, device_id, nonce),
        'X-Ladon': ladon(APP_AID, timestamp, nonce[2:6]),
    }
    stub = body_stub(body)
    if stub:
        headers['X-SS-STUB'] = stub
    return headers


# --- 弹幕 / 评论 scheme (port of provider_hongguo_comment_sign.go) ----------
# The danmaku (弹幕) endpoint uses a *different* Gorgon/Argus construction than
# the player endpoint: its nonce drives the Gorgon key bytes directly and the
# Argus message carries the 评论 app id (3019) and its own version string.

COMMENT_APP_ID = '3019'
COMMENT_VERSION = '6.8.1.32'


def _comment_argus(query, timestamp, nonce):
    nonce = bytes(nonce)
    message = b''
    message = _proto_varint(message, 1, 0x20200929 * 2)
    message = _proto_varint(message, 2, 2)
    message = _proto_varint(
        message, 3, struct.unpack('<I', nonce[6:10])[0])
    message = _proto_bytes(message, 4, COMMENT_APP_ID.encode('ascii'))
    message = _proto_bytes(message, 6, AUTH_ID.encode('ascii'))
    message = _proto_bytes(message, 7, COMMENT_VERSION.encode('ascii'))
    message = _proto_bytes(message, 8, SDK_VERSION_TAG.encode('ascii'))
    message = _proto_varint(message, 9, 135135744)
    message = _proto_bytes(message, 10, bytes(8))
    message = _proto_varint(message, 12, timestamp * 2)
    message = _proto_bytes(message, 13, sm3(bytes(16))[:6])
    message = _proto_bytes(message, 14, sm3(query.encode('utf-8'))[:6])

    nested = bytes((8, (2 + (nonce[10] % 49) * 2) & 0xff))
    for field in (2, 3, 4):
        nested += _uvarint(field << 3) + _uvarint(1388734)
    message = _proto_bytes(message, 15, nested)
    message = _proto_bytes(message, 20, b'none')
    message = _proto_varint(message, 21, 738)

    data = bytearray(_pad(message))
    seed = _ARGUS_KEY + b'\x3c\xcc\x56\x7b' + _ARGUS_KEY
    derived = sm3(seed)
    rounds = [struct.unpack('<Q', derived[i * 8:i * 8 + 8])[0] for i in range(4)]
    rounds.extend([0] * 68)
    for i in range(4, 72):
        mixed = _ror64(rounds[i - 1], 3) ^ rounds[i - 3]
        mixed ^= _ror64(mixed, 1)
        rounds[i] = ((~rounds[i - 4] & MASK64) ^ mixed
                     ^ ((0x3dc94c3a046d678b >> ((i - 4) % 62)) & 1) ^ 3) & MASK64

    for offset in range(0, len(data), 16):
        left, right = struct.unpack('<2Q', bytes(data[offset:offset + 16]))
        for rnd in rounds:
            left, right = right, (left
                                  ^ ((_rol64(right, 1) & _rol64(right, 8)) & MASK64)
                                  ^ _rol64(right, 2)
                                  ^ rnd) & MASK64
        data[offset:offset + 8] = _le64(left)
        data[offset + 8:offset + 16] = _le64(right)

    for i in range(len(data)):
        data[i] ^= _ARGUS_XOR[i % 8]
    data = bytearray(_ARGUS_XOR) + data
    data.reverse()

    container = bytearray(_ARGUS_CONTAINER) + data
    container = bytearray(_pad(bytes(container) + b'\x56\x7b'))
    encrypted = _aes_cbc(_md5(_ARGUS_KEY[:16]), _md5(_ARGUS_KEY[16:]),
                         bytes(container))
    return base64.b64encode(b'\x3c\xcc' + encrypted).decode('ascii')


def _comment_gorgon(query, timestamp, nonce):
    nonce = bytes(nonce)
    head2 = (nonce[0] % 7 + 1) << 5
    head3 = 0xe0 | (nonce[1] & 15)

    seed = bytearray(20)
    seed[0:4] = _md5(query.encode('utf-8'))[:4]
    seed[12:16] = bytes((0, 1, 7, 4))
    seed[16:20] = struct.pack('>I', timestamp & MASK32)

    key = (0x4a, 0, 0x16, head3, 0x47, 0x6c, 0, head2)
    box = list(range(256))
    j = 0
    for i in range(256):
        j = (j + box[i] + key[i & 7]) & 0xff
        box[i], box[j] = box[j], box[i]
    j = 0
    for offset in range(20):
        i = (offset + 1) & 0xff
        j = (j + box[i]) & 0xff
        box[i], box[j] = box[j], box[i]
        seed[offset] ^= box[(box[i] + box[j]) & 0xff]
    for i in range(20):
        seed[i] = _reverse8(_rol8(seed[i], 4) ^ seed[(i + 1) % 20]) ^ 0xeb

    return (bytes((0x84, 4, head2, head3, 0, 0)) + bytes(seed)).hex()


def sign_comment_headers(query, timestamp=None, nonce=None):
    """Signature headers for the 弹幕/评论 endpoint."""
    import os as _os
    if timestamp is None:
        timestamp = int(time.time())
    if nonce is None:
        nonce = _os.urandom(11)
    return {
        'X-Gorgon': _comment_gorgon(query, timestamp, nonce),
        'X-Khronos': str(timestamp),
        'X-SS-Req-Ticket': str(int(time.time() * 1000)),
        'X-SS-STUB': '',
        'X-Argus': _comment_argus(query, timestamp, nonce),
        'X-Ladon': ladon(COMMENT_APP_ID, timestamp, nonce[2:6]),
    }
