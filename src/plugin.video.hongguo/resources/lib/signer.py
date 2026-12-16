# SPDX-License-Identifier: GPL-3.0-only
"""Python port of N3urda/hongguoTV Signer.kt, derived from drpys 22261ad.

The protocol has three hash branches.  Like upstream, this implementation
selects branch zero by advancing the millisecond request ticket.
All operations are local and use Python's standard library.  Never log the
resulting URL or headers: they contain request authentication material.
"""
import base64
import hashlib
import os
import random as _random
import struct
import time
from dataclasses import dataclass, field
from urllib.parse import quote

from .aes_v3 import AesV3
from .vendor_constants import (APP_UA, DEVICE, HASH_TABLE, VIDEO_UA, V5_FIELD21,
                               V5_LICENSE, V5_MAGIC, V5_SIGN_KEY)

MASK32 = 0xffffffff
MASK64 = 0xffffffffffffffff


def _rol(value, shift):
    value &= MASK32
    shift &= 31
    return ((value << shift) | (value >> ((32 - shift) & 31))) & MASK32


def _ror(value, shift):
    return _rol(value, -shift)


def _ror64(value, shift):
    value &= MASK64
    shift &= 63
    return ((value >> shift) | (value << ((64 - shift) & 63))) & MASK64


def _le32(value):
    return struct.pack('<I', value & MASK32)


def _be32(value):
    return struct.pack('>I', value & MASK32)


def _le64(value):
    return struct.pack('<Q', value & MASK64)


def _b64(value):
    return base64.b64encode(value).decode('ascii')


def sm3_python(data):
    """SM3 fallback for Kodi Python/OpenSSL builds without hashlib SM3."""
    data = bytearray(data)
    bits = len(data) * 8
    data.append(0x80)
    data.extend(b'\0' * ((56 - len(data)) % 64))
    data.extend(struct.pack('>Q', bits))
    state = [0x7380166f, 0x4914b2b9, 0x172442d7, 0xda8a0600,
             0xa96f30bc, 0x163138aa, 0xe38dee4d, 0xb0fb0e4e]

    def p0(value):
        return value ^ _rol(value, 9) ^ _rol(value, 17)

    def p1(value):
        return value ^ _rol(value, 15) ^ _rol(value, 23)

    for at in range(0, len(data), 64):
        words = list(struct.unpack('>16I', data[at:at + 64]))
        for j in range(16, 68):
            words.append((p1(words[j - 16] ^ words[j - 9] ^ _rol(words[j - 3], 15))
                          ^ _rol(words[j - 13], 7) ^ words[j - 6]) & MASK32)
        extra = [words[j] ^ words[j + 4] for j in range(64)]
        a, b, c, d, e, f, g, h = state
        for j in range(64):
            tj = 0x79cc4519 if j < 16 else 0x7a879d8a
            ar = _rol(a, 12)
            s1 = _rol((ar + e + _rol(tj, j)) & MASK32, 7)
            s2 = s1 ^ ar
            ff = a ^ b ^ c if j < 16 else (a & b) | (a & c) | (b & c)
            gg = e ^ f ^ g if j < 16 else (e & f) | ((~e) & g)
            t1 = (ff + d + s2 + extra[j]) & MASK32
            t2 = (gg + h + s1 + words[j]) & MASK32
            a, b, c, d = t1, a, _rol(b, 9), c
            e, f, g, h = p0(t2), e, _rol(f, 19), g
        state = [x ^ y for x, y in zip(state, (a, b, c, d, e, f, g, h))]
    return struct.pack('>8I', *state)


def sm3(data):
    try:
        return hashlib.new('sm3', data).digest()
    except (ValueError, TypeError):
        return sm3_python(data)


def _md5(data):
    # MD5 is part of the upstream wire protocol, not password storage.
    try:
        return hashlib.md5(data, usedforsecurity=False).digest()
    except TypeError:  # Python 3.8
        return hashlib.md5(data).digest()


def _varint(value):
    out = bytearray()
    while value > 127:
        out.append((value & 127) | 128)
        value >>= 7
    out.append(value)
    return bytes(out)


def _proto(*fields):
    out = bytearray()
    for field_value in fields:
        tag, value = field_value[:2]
        kind = field_value[2] if len(field_value) > 2 else 'string'
        if kind == 'sint':
            out.extend(_varint(tag << 3))
            out.extend(_varint(-value * 2 - 1 if value < 0 else value * 2))
        elif kind == 'float':
            out.extend(_varint((tag << 3) | 5))
            out.extend(struct.pack('<f', value))
        else:
            data = value if isinstance(value, bytes) else str(value).encode('utf-8')
            if data:
                out.extend(_varint((tag << 3) | 2))
                out.extend(_varint(len(data)))
                out.extend(data)
    return bytes(out)


def encode(values):
    # java.net.URLEncoder keeps '*' and upstream then restores '~'.
    return '&'.join('{}={}'.format(quote(str(k), safe='~*'), quote(str(v), safe='~*'))
                    for k, v in values.items())


@dataclass(frozen=True)
class SignedRequest:
    url: str = field(repr=False)
    headers: dict = field(repr=False)
    body: bytes = field(default=None, repr=False)


class Signer:
    def __init__(self, clock=None, random=None, process_nonce=None, process_started=None):
        self.clock = clock or (lambda: int(time.time() * 1000))
        self.random = random or _random.SystemRandom().random
        self.process_started = int(process_started) if process_started is not None \
            else int(self.clock())
        # Medusa embeds a per-process nonce (cold start) and a derived device
        # token: 24 base64url chars, 'A'-prefixed to 25 (upstream Signer.kt).
        nonce = process_nonce or base64.urlsafe_b64encode(
            os.urandom(18)).decode('ascii').rstrip('=')
        self.process_nonce = nonce
        self.device_token = ('A' + (nonce + 'A' * 24)[:24]
                             if len(nonce) != 25 or not nonce.startswith('A')
                             else nonce)

    def _rand(self):
        return int(self.random() * 4294967296.0) & MASK32

    @staticmethod
    def _get_iv(initial, data):
        value = initial & MASK32
        for i, byte in enumerate(data):
            if i & 1 == 0:
                value = (value >> 4) ^ value ^ (value << 6) ^ byte
            else:
                value = ~((value >> 7) ^ value ^ (byte | (value << 12)))
            value &= MASK32
        return value

    def _iv(self, query, body, timestamp):
        return self._get_iv(self._get_iv(self._get_iv(0x20230928, query), body),
                            _le32(timestamp))

    def branch(self, query, body, timestamp):
        return (self._iv(sm3(query.encode('utf-8')),
                         _md5(body) if body is not None else bytes(16), timestamp) & 15) % 3

    @staticmethod
    def _sum_md5(data):
        check = 0x20220420
        for i in range(12):
            temp = (check >> (3 if i & 1 == 0 else 5)) ^ check
            check = data[i] ^ (check << 7) if i & 1 == 0 else ~(data[i] | (check << 11))
            check = (check ^ temp) & MASK32
        return (check | 4) ^ 0x1000000

    def hash_f13(self, query, body, timestamp):
        variant = self._iv(query, body, timestamp) & 15
        if variant % 3:
            raise ValueError('Unsupported hash branch')
        index = variant // 3
        iv_v1 = (0xc4a78580, 0xb3c0fd39, 0xc58c5686, 0xc9aa3ba7,
                 0xf5a7adf2, 0x963c2ed1)[index]
        count = (iv_v1 + timestamp) & MASK32
        tt = [_ror(value, (count + 1) & 255) for value in HASH_TABLE]
        shift = (count + 2) & 7
        pad = bytes(((value | (value << 8)) >> shift) & 255 for value in (0xfa, 0x45, 0x61, 0xd7))
        data = query + body + _le32(timestamp) + pad + bytes.fromhex('00000000000001a0')
        di = list(struct.unpack('>16I', data))
        for i in range(112):
            x, y = di[i + 1], di[i + 14]
            di.append((di[i] + di[i + 9] + (_rol(x, 14) ^ _rol(x, 25) ^ (x >> 3))
                       + (_rol(y, 13) ^ _rol(y, 15) ^ (y >> 10))) & MASK32)
        initial = [_ror(value, count) for value in
                   (0x7aba4fc8, 0x67166507, 0x6403fa00, 0x340f512f,
                    984304912, 3005047866, 2874125293, 2152413264)]
        chosen = (
            (101, 5, 7, 6, 3, 2, 1, 0, 5, 4, 3),
            (96, 0, 6, 7, 5, 3, 2, 1, 5, 4, 4),
            (96, 7, 6, 2, 1, 4, 0, 5, 4, 3, 5),
            (99, 3, 6, 2, 4, 5, 1, 0, 0, 7, 6),
            (96, 0, 5, 6, 7, 3, 1, 2, 5, 4, 4),
            (100, 2, 0, 3, 5, 4, 6, 7, 2, 1, 5),
        )[index]
        d = initial[:]
        for i in range(chosen[0]):
            base = (iv_v1 + i) & MASK32
            n1 = ((d[chosen[3]] ^ d[chosen[4]]) & d[chosen[1]]) ^ d[chosen[3]]
            n2 = _rol(d[chosen[1]], 26) ^ _rol(d[chosen[1]], 21) ^ _rol(d[chosen[1]], 7)
            n4 = (di[base & 127] + n1 + n2 + tt[base & 63] + d[chosen[5]]) & MASK32
            n5 = _rol(d[chosen[2]], 30) ^ _rol(d[chosen[2]], 19) ^ _rol(d[chosen[2]], 10)
            n6 = (d[chosen[2]] & d[chosen[6]]) | ((d[chosen[2]] | d[chosen[6]]) & d[chosen[7]])
            old = d[chosen[9]]
            d.insert(0, d.pop())
            d[chosen[10]] = (n5 + n6 + n4) & MASK32
            d[chosen[8]] = (old + n4) & MASK32
        result = b''.join(_be32(d[i] + initial[i]) for i in range(8))
        folded = bytes(a ^ b for a, b in zip(result[:16], result[16:]))
        return folded + _le32(self._sum_md5(folded))

    def gorgon(self, query, body, timestamp, random):
        data = (_md5(query.encode('utf-8'))[:4]
                + (_md5(body)[:4] if body is not None else bytes(4))
                + bytes(4) + _le32(67503104) + _be32(timestamp))
        key = (0x4a, 0x40, 0x16, (random >> 8) & 255, 0x47, 0x6c, 1, random & 255)
        s, j = list(range(256)), 0
        for i in range(256):
            j = (j + s[i] + key[i % 8]) & 255
            s[i] = s[j]
        j, out = 0, bytearray()
        for n, value in enumerate(data):
            i = n + 1
            j += s[i]
            y = s[j & 255]
            s[i] = y
            out.append(value ^ s[(y + y) & 255])
        for i in range(len(out)):
            value = ((out[i] >> 4) | (out[i] << 4)) & 255
            nxt = out[i + 1] if i + 1 < len(out) else out[0]
            value = value ^ nxt
            reversed_byte = int('{:08b}'.format(value)[::-1], 2)
            out[i] = ~(reversed_byte ^ 20) & 255
        return (bytes.fromhex('8404') + bytes((random & 255, (random >> 8) & 255, 0x40, 1)) + out).hex()

    @staticmethod
    def _device_proto(device_id=None):
        return _proto(
            (1, 1, 'sint'), (2, 2, 'sint'), (3, '8662'),
            (4, device_id or DEVICE['device_id']),
            (5, 'Ai6svO3PyrwDOUSmO6ZcResxu'), (6, '!noperm!'), (7, -888888, 'sint'),
            (8, -888888, 'sint'), (9, 3, 'sint'), (10, -888888, 'sint'), (11, '!notset!'),
            (12, 'Asia/Shanghai,8'), (13, 'zh_CN'), (14, 4, 'sint'),
            (16, 255.24993896484375, 'float'), (17, 35.58599090576172, 'float'),
            (18, 3.467449188232422, 'float'), (19, 3.467449188232422, 'float'),
            (20, 255.1754913330078, 'float'), (21, 42.17544174194336, 'float'),
            (22, '16'), (23, 41, 'sint'), (24, 36, 'sint'),
            (25, 1728388016635, 'sint'), (26, 1728388016635, 'sint'),
            (27, 1728388016635, 'sint'), (28, 1728388016637, 'sint'), (29, -1, 'sint'),
            (30, '25053RT47C'), (31, 'Redmi'), (32, '25053RT47C'), (33, '25053RT47C'),
            (34, 'Xiaomi'), (35, 'Redmi'), (36, 'Redmi'), (38, 31, 'sint'),
        )

    @staticmethod
    def _xmxor(data, key):
        encoded = [0] * len(data)
        for i, value in enumerate(data):
            at = (i * 4) & 28
            d0, d1 = key[at:at + 2]
            d2 = (((value << 4) | (value >> 4)) & 255) + d0
            d2 = ~d2 ^ d1
            d2 = (((d2 & 255) << 3) | ((d2 & 255) >> 5)) & 255
            d2 = (d2 + d1) & 255
            d2 = (d2 ^ d0) & 255
            encoded[len(data) - i - 1] = ~d2 & 255
        last, first = encoded[-1] ^ encoded[-2], encoded[0]
        encoded[0] = (~last + first) & 255
        encoded[1] = ((encoded[0] ^ encoded[-1] ^ 254) + encoded[1]) & 255
        encoded[2] = (encoded[2] + ((last - first)
                      ^ (((encoded[1] << 3) | (encoded[1] >> 5)) & 255) ^ 2)) & 255
        for i in range(len(encoded) - 4):
            temp = (((encoded[i + 2] << 3) | (encoded[i + 2] >> 5)) & 255) ^ encoded[i + 1] ^ (i + 3)
            encoded[i + 3] = (~temp + encoded[i + 3]) & 255
        encoded[-1] ^= encoded[-2]
        encoded[0] = ((encoded[0] ^ encoded[1]) + sum(encoded[1:])) & 255
        return bytes(encoded)

    def medusa(self, url, body, timestamp, device_id=None, version_name=None):
        body_md5 = _md5(body) if body is not None else bytes(16)
        query = url.split('?', 1)[1].encode('utf-8')
        query_sm3 = sm3(query)
        query_body_ts = self.hash_f13(query_sm3, body_md5, timestamp)
        nested = _proto((1, 111, 'sint'), (2, 10, 'sint'), (3, 694367, 'sint'), (5, 586952199, 'sint'))
        message_rand = self._rand()
        env_launch, env_pid = int(self.random() * 21) + 100, int(self.random() * 2000) + 10001
        version = version_name or DEVICE['version_name']
        env = _proto((1, env_launch, 'sint'), (2, 146331399, 'sint'), (3, 146331396, 'sint'),
                     (5, 7, 'sint'), (6, 'v04.06.04.03-bugfix'), (7, env_pid, 'sint'),
                     (12, self._device_proto(device_id)),
                     (13, _proto((1, self.clock() // 1000, 'sint'), (2, -2, 'sint'), (4, 200, 'sint'))),
                     (14, version))
        query_hash = sm3(query + body_md5 + b'none')
        message = _proto(
            (1, bytes.fromhex('f7e85ffad7d7dc3bd62ac87057cf6118')), (2, 3, 'sint'),
            (3, message_rand, 'sint'), (4, '8662'), (5, device_id or DEVICE['device_id']), (6, '1588093228'),
            (7, version), (8, 'v04.06.04-ml-android'), (9, 67503104, 'sint'),
            (10, bytes.fromhex('4001000000000000')), (12, timestamp, 'sint'),
            (13, query_body_ts), (14, query_sm3[:6]), (15, nested),
            (16, 'AXYQOS6n2m60x1fVZHIrH3iol'), (17, timestamp, 'sint'), (19, query_hash),
            (20, 'none'), (21, 312, 'sint'), (23, env),
            (24, '{"cmr":16777216,"cmr2":16777216,"un_h":1879194040,"vpn":0,"kd":0,"fkd":3672518972,"pd":-1872573247,"dyn":"","do":0,"tk":true}'))
        r = self._rand()
        sign_key = bytes.fromhex('8ebdfa3806ecc5cee79423e6029ed82540bc2218bb7eaef71cb691f7aa8aa2f5')
        key_hash = sm3(sign_key + _le32(r) + sign_key)
        d1 = (r >> 16) & 255
        seed = _le32(~(((d1 << 11) | (r >> 24)) ^ (d1 >> 5) ^ d1))
        transformed = (bytes.fromhex('4001000000000000') + self._xmxor(message, key_hash))[::-1]
        transformed = bytes(value ^ seed[(~i) & 3] for i, value in enumerate(transformed))
        check = ((query_sm3[0] & 63) << 14) | 0x18000001 | ((query_body_ts[0] & 63) << 8)
        packed = (b'\x35' + _le32(self._rand()) + _le32(check) + transformed
                  + bytes(((r >> 16) & 255, (r >> 24) & 255)))
        encrypted = AesV3(bytes.fromhex('f1593376766ea98d34f31b057a9d5be4'), timestamp).encrypt(
            packed, bytes.fromhex('1fe109a4125283f418de9e051a969e12'))
        version_bytes = bytes.fromhex('03000000f7e85ffad7d7dc3bd62ac87057cf6118')
        prefix = b''.join(_le32(value ^ timestamp) for value in struct.unpack('<5I', version_bytes))
        return _b64(prefix + bytes((r & 255, (r >> 8) & 255, 0, 1)) + encrypted)

    def helios(self, timestamp):
        random = self._rand()
        ascii_hex = _md5(_le32(random) + b'8662').hex().encode('ascii')
        words = list(struct.unpack('<4Q', ascii_hex))
        table = [words[0]]
        b0, b8 = words.pop(0), words.pop(0)
        for i in range(34):
            x8 = ((_ror64(b8, 8) + b0) & MASK64) ^ i
            words.append(x8)
            x8 ^= _ror64(b0, 61)
            table.append(x8)
            b0, b8 = x8, words.pop(0)
        data = '{}-1588093228-8662'.format(timestamp).encode('ascii')
        padding = 16 - len(data) % 16
        data += bytes((padding,)) * padding
        output = _le32(random)
        for at in range(0, len(data), 16):
            a, b = struct.unpack('<2Q', data[at:at + 16])
            for i in range(34):
                b = table[i] ^ ((a + _ror64(b, 8)) & MASK64)
                a = b ^ _ror64(a, 61)
            output += _le64(a) + _le64(b)
        return _b64(output)

    def sign(self, base, values, body=None):
        now = int(self.clock())
        timestamp = now // 1000
        for offset in range(128):
            ticket = now + offset
            params = dict(values)
            params.update(ts=str(timestamp), _rticket=str(ticket))
            query = encode(params)
            if self.branch(query, body, timestamp) != 0:
                continue
            url = base + '?' + query
            random = int(self.random() * 65536)
            headers = {
                'User-Agent': VIDEO_UA if body is not None else APP_UA,
                'Accept': 'application/json; charset=utf-8,application/x-protobuf',
                'x-ss-req-ticket': str(ticket), 'x-tt-request-tag': 't=0;n=0',
                'sdk-version': '2', 'passport-sdk-version': '50561', 'x-xs-from-web': '0',
                'x-khronos': str(timestamp), 'x-ladon': _b64(_be32(timestamp)),
                'x-argus': _b64(_le32(timestamp)),
                'x-gorgon': self.gorgon(query, body, timestamp, random),
                'x-helios': self.helios(timestamp),
                'x-medusa': self.medusa(url, body, timestamp), 'x-tt-dt': '',
            }
            if body is not None:
                headers.update({'Content-Type': 'application/json; charset=UTF-8',
                                'x-vc-bdturing-sdk-version': '3.7.2.cn',
                                'x-ss-stub': _md5(body).hex().upper()})
            return SignedRequest(url, headers, body)
        raise ValueError('无法生成请求签名')

    def sign_playback(self, base, values, body=None, device_id=None, version_name=None):
        """Player signature used by the official App (port of Signer.signPlayback).

        Same envelope as :meth:`sign` but without the public ``ts`` query
        parameter and the ``x-tt-request-tag`` / ``passport-sdk-version`` headers;
        it carries the player ``_rticket`` only and adds the regional
        ``x-tt-store-region`` headers.  The medusa blob is bound to the
        *registered* ``device_id`` so upstream's identity check passes.
        """
        now = int(self.clock())
        timestamp = now // 1000
        for offset in range(128):
            ticket = now + offset
            params = dict(values)
            params.update(_rticket=str(ticket))
            query = encode(params)
            if self.branch(query, body, timestamp) != 0:
                continue
            url = base + '?' + query
            random = int(self.random() * 65536)
            headers = {
                'User-Agent': VIDEO_UA,
                'Accept': 'application/json; charset=utf-8,application/x-protobuf',
                'x-ss-req-ticket': str(ticket), 'sdk-version': '2',
                'x-xs-from-web': '0', 'x-khronos': str(timestamp),
                'x-ladon': _b64(_be32(timestamp)),
                'x-argus': _b64(_le32(timestamp)),
                'x-gorgon': self.gorgon(query, body, timestamp, random),
                'x-helios': self.helios(timestamp),
                'x-medusa': self.medusa(url, body, timestamp, device_id, version_name),
                'x-tt-dt': '', 'x-tt-store-region': 'cn', 'x-tt-store-region-src': 'did',
            }
            if body is not None:
                headers.update({'Content-Type': 'application/json; charset=utf-8',
                                'x-ss-stub': _md5(body).hex().upper()})
            return SignedRequest(url, headers, body)
        raise ValueError('无法生成播放签名')

    # ------------------------------------------------------------------
    # v5 (SDK v04.10.03, app 7.4.7.32) — port of Signer.kt mobileV5.
    #
    # Since hongguoTV 0.16.30 (2026-12) the player endpoints answer the legacy
    # envelope (branch %3, field21=312, flags 4480..) for *freshly registered*
    # anonymous devices with an empty 200 body.  The current app instead emits
    # the zero-flag envelope below: hash branch gated on (iv&15)==12, fixed f13
    # IV, zero floats, device token, V5 license/magic, field21=369.
    # ------------------------------------------------------------------

    def branch_v5(self, query, body, timestamp):
        iv = self._iv(sm3(query.encode('utf-8')),
                      _md5(body) if body is not None else bytes(16), timestamp)
        return 0 if (iv & 15) == 12 else 1

    def hash_f13_v5(self, query, body, timestamp):
        variant = self._iv(query, body, timestamp) & 15
        if variant != 12:
            raise ValueError('Unsupported v5 hash branch')
        iv_v1 = 0x9d4a97c2
        count = (iv_v1 + timestamp) & MASK32
        tt = [_ror(value, (count + 1) & 255) for value in HASH_TABLE]
        shift = (count + 2) & 7
        pad = bytes(((value | (value << 8)) >> shift) & 255
                    for value in (0xfa, 0x45, 0x61, 0xd7))
        data = query + body + _le32(timestamp) + pad + bytes.fromhex('00000000000001a0')
        di = list(struct.unpack('>16I', data))
        for i in range(112):
            x, y = di[i + 1], di[i + 14]
            di.append((di[i] + di[i + 9] + (_rol(x, 14) ^ _rol(x, 25) ^ (x >> 3))
                       + (_rol(y, 13) ^ _rol(y, 15) ^ (y >> 10))) & MASK32)
        initial = [_ror(value, count) for value in
                   (0x7aba4fc8, 0x67166507, 0x6403fa00, 0x340f512f,
                    984304912, 3005047866, 2874125293, 2152413264)]
        chosen = (96, 1, 3, 4, 0, 6, 5, 2, 0, 7, 7)
        d = initial[:]
        for i in range(chosen[0]):
            base = (iv_v1 + i) & MASK32
            n1 = ((d[chosen[3]] ^ d[chosen[4]]) & d[chosen[1]]) ^ d[chosen[3]]
            n2 = _rol(d[chosen[1]], 26) ^ _rol(d[chosen[1]], 21) ^ _rol(d[chosen[1]], 7)
            n4 = (di[base & 127] + n1 + n2 + tt[base & 63] + d[chosen[5]]) & MASK32
            n5 = _rol(d[chosen[2]], 30) ^ _rol(d[chosen[2]], 19) ^ _rol(d[chosen[2]], 10)
            n6 = (d[chosen[2]] & d[chosen[6]]) | ((d[chosen[2]] | d[chosen[6]]) & d[chosen[7]])
            old = d[chosen[9]]
            d.insert(0, d.pop())
            d[chosen[10]] = (n5 + n6 + n4) & MASK32
            d[chosen[8]] = (old + n4) & MASK32
        result = b''.join(_be32(d[i] + initial[i]) for i in range(8))
        folded = bytes(a ^ b for a, b in zip(result[:16], result[16:]))
        return folded + _le32(self._sum_md5(folded) | 0x20)

    def helios_v5(self, timestamp):
        random = self._rand()
        ascii_hex = _md5(_le32(random) + b'8662').hex().encode('ascii')
        words = [struct.unpack_from('<Q', ascii_hex, at)[0] for at in range(0, 32, 8)]
        table = [words[0]]
        b0, b8 = words.pop(0), words.pop(0)
        for i in range(34):
            x8 = ((_ror64(b8, 8) + b0) & MASK64) ^ i
            words.append(x8)
            x8 ^= _ror64(b0, 61)
            table.append(x8 & MASK64)
            b0, b8 = x8 & MASK64, words.pop(0)
        data = '{}-{}-8662'.format(timestamp, V5_LICENSE).encode('ascii')
        padding = 16 - len(data) % 16
        data += bytes((padding,)) * padding
        output = _le32(random)
        for at in range(0, len(data), 16):
            a, b = struct.unpack_from('<2Q', data, at)
            for i in range(34):
                b = (table[i] ^ ((a + _ror64(b, 8)) & MASK64)) & MASK64
                a = (b ^ _ror64(a, 61)) & MASK64
            output += _le64(a) + _le64(b)
        return _b64(output)

    def _device_proto_v5(self, who):
        started = self.process_started
        device_type = who.get('device_type') or DEVICE.get('device_type', '25053RT47C')
        # Upstream: who["device_brand"]?.takeIf { it.isNotEmpty() } ?: "HONOR"
        brand = who.get('device_brand') or 'HONOR'
        return _proto(
            (1, 1, 'sint'), (2, 2, 'sint'), (3, '8662'),
            (4, str(who['device_id'])), (5, self.device_token), (6, '!noperm!'),
            (7, -888888, 'sint'), (8, -888888, 'sint'), (9, 3, 'sint'),
            (10, -888888, 'sint'), (11, '!notset!'), (12, 'Asia/Shanghai,8'),
            (13, 'zh_CN'), (14, 4, 'sint'),
            (16, 0.0, 'float'), (17, 0.0, 'float'), (18, 0.0, 'float'),
            (19, 0.0, 'float'), (20, 0.0, 'float'), (21, 0.0, 'float'),
            (22, str(who.get('os_version', '16'))), (23, 41, 'sint'), (24, 36, 'sint'),
            (25, started, 'sint'), (26, started, 'sint'), (27, started, 'sint'),
            (28, int(self.clock()), 'sint'), (29, -1, 'sint'),
            (30, device_type), (31, brand), (32, device_type), (33, device_type),
            (34, brand), (35, brand), (36, brand), (38, 31, 'sint'),
        )

    def medusa_v5(self, url, body, timestamp, who):
        query = sm3(url.split('?', 1)[1].encode('utf-8'))
        f13 = self.hash_f13_v5(query, _md5(body) if body is not None else bytes(16),
                               timestamp)
        flags = bytes(8)  # the current app sends an all-zero envelope flag
        version = who.get('version_name') or DEVICE['version_name']
        env_launch, env_pid = int(self.random() * 21) + 100, int(self.random() * 2000) + 10001
        device_info = self._device_proto_v5(who)
        env = _proto(
            (1, env_launch, 'sint'), (2, 247235599, 'sint'), (3, 247235596, 'sint'),
            (5, 7, 'sint'), (6, 'v04.10.03.04-bugfix'), (7, env_pid, 'sint'),
            (8, who.get('channel') or DEVICE['channel']),
            (12, device_info),
            (13, _proto((1, timestamp, 'sint'), (2, -2, 'sint'), (4, 200, 'sint'))),
            (14, version))
        message = _proto(
            (1, V5_MAGIC), (2, 5, 'sint'), (3, self._rand(), 'sint'),
            (4, '8662'), (5, str(who['device_id'])), (6, V5_LICENSE),
            (7, version), (8, 'v04.10.03-ml-android'), (9, 0x040a0300, 'sint'),
            (10, flags), (12, timestamp, 'sint'), (13, f13), (14, query[:6]),
            (15, _proto((1, 305, 'sint'), (2, 4, 'sint'), (3, 694367, 'sint'),
                        (5, 1621072674, 'sint'))),
            (16, self.device_token),
            (17, timestamp, 'sint'), (20, 'none'), (21, V5_FIELD21, 'sint'), (23, env),
            (24, '{"cmr":16777216,"cmr2":16777216,"un_h":11,"vpn":0,"kd":0,'
                 '"dyn":"","do":1,"tk":true}'))
        nonce = self._rand()
        key_hash = sm3(V5_SIGN_KEY + _le32(nonce) + V5_SIGN_KEY)
        high = (nonce >> 16) & 255
        seed = _le32(~(((high << 11) | (nonce >> 24)) ^ (high >> 5) ^ high))
        transformed = bytearray((flags + self._xmxor(message, key_hash))[::-1])
        for i in range(len(transformed)):
            transformed[i] ^= seed[(-(i + 1)) & 3]
        check = 0x18000001 | ((query[0] & 63) << 14) | ((f13[0] & 63) << 8)
        packed = (b'\xca' + _le32(self._rand()) + _le32(check) + bytes(transformed)
                  + bytes(((nonce >> 16) & 255, (nonce >> 24) & 255)))
        encrypted = AesV3(_md5(V5_SIGN_KEY[:16]), timestamp, v5=True).encrypt(
            packed, _md5(V5_SIGN_KEY[16:32]))
        prefix = bytearray(_le32(5) + V5_MAGIC)
        stamp = _le32(timestamp)
        for i in range(len(prefix)):
            prefix[i] ^= stamp[i & 3]
        return _b64(bytes(prefix) + bytes((nonce & 255, (nonce >> 8) & 255, 0, 1))
                    + encrypted)

    def sign_playback_v5(self, base, values, body=None, now=None):
        """Mobile V5 playback request (port of Signer.signPlayback, mobileV5).

        The player accepts only ``x-khronos`` / ``x-helios`` / ``x-medusa`` for
        this envelope; the medusa identity is bound to the *query* device pair.
        ``values`` must carry device_id, iid, cdid, channel, device_type,
        device_brand, os_version and version_name.
        """
        if now is None:
            now = int(self.clock())
        timestamp = now // 1000
        for offset in range(1024):
            ticket = now + offset
            query = encode(dict(values, _rticket=str(ticket)))
            if self.branch_v5(query, body, timestamp) != 0:
                continue
            url = base + '?' + query
            headers = {
                'x-khronos': str(timestamp),
                'x-helios': self.helios_v5(timestamp),
                'x-medusa': self.medusa_v5(url, body, timestamp, values),
            }
            if body is not None:
                headers['Content-Type'] = 'application/json; charset=utf-8'
                headers['x-ss-stub'] = _md5(body).hex().upper()
            return SignedRequest(url, headers, body)
        raise ValueError('无法生成 v5 播放签名')
