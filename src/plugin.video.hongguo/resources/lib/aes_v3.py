# SPDX-License-Identifier: GPL-3.0-only
"""Port of hongguoTV AesV3.kt / drpys 22261ad.

This protocol-specific transform is NOT standard AES.  It is only used by the
upstream request signer; media encryption is implemented in media_crypto.py.
"""
import struct

from .vendor_constants import SBOX, V5_SBOX


_V5_CON = ((2, 0, 3, 1), (1, 3, 2, 0), (3, 2, 1, 0), (2, 3, 1, 0))
_V5_ORDER = (
    (0, 9, 14, 15, 4, 13, 2, 7, 8, 1, 6, 3, 12, 5, 10, 11),
    (0, 9, 14, 11, 4, 13, 2, 3, 8, 1, 6, 15, 12, 5, 10, 7),
    (0, 9, 14, 3, 4, 13, 2, 15, 8, 1, 6, 11, 12, 5, 10, 7),
    (0, 9, 14, 15, 4, 13, 2, 3, 8, 1, 6, 11, 12, 5, 10, 7),
)
_V5_INITIAL = (0xbbb5de72, 0xd4638d5b, 0x92a5f73b, 0x89f8a1c9)


class AesV3:
    def __init__(self, key, timestamp, v5=False):
        word = timestamp & 3
        self.box = (V5_SBOX if v5 else SBOX)[word * 256:(word + 1) * 256]
        self.con = (_V5_CON if v5 else
                    ((1, 0, 2, 3), (2, 0, 3, 1), (0, 1, 3, 2),
                     (1, 0, 2, 3)))[word]
        self.order = (_V5_ORDER if v5 else (
            (0, 9, 14, 11, 4, 13, 2, 7, 8, 1, 6, 15, 12, 5, 10, 3),
            (0, 9, 14, 15, 4, 13, 2, 7, 8, 1, 6, 3, 12, 5, 10, 11),
            (0, 9, 14, 7, 4, 13, 2, 11, 8, 1, 6, 3, 12, 5, 10, 15),
            (0, 9, 14, 11, 4, 13, 2, 7, 8, 1, 6, 15, 12, 5, 10, 3),
        ))[word]
        self.wire = ((6, 5, 3, 4, 2, 7, 1, 0) if v5
                     else (5, 6, 2, 4, 3, 1, 0, 7))
        self.compact = ((1, 7, 3, 6, 2, 0, 4, 5) if v5
                        else (1, 6, 0, 7, 2, 4, 5, 3))
        initial = (_V5_INITIAL if v5 else
                   (0xca025ddc, 0x823dc546, 0xc9420583, 0xc298225f))[word]
        if len(key) != 16:
            raise ValueError("AesV3 requires a 16-byte key")
        expanded = [a ^ b for a, b in zip(struct.pack('<I', initial) * 4, key)] + [0] * 32
        rounds = 8
        for i in range(4, 12):
            at = 4 * (i - 1)
            a, b, c, d = expanded[at:at + 4]
            if i & 3 == 0:
                a, b, c, d = (((initial >> (rounds & 24)) ^ self.box[b]) & 255,
                              self.box[c], self.box[d], self.box[a])
            rounds += 2
            expanded[at + 4:at + 8] = [a ^ expanded[at - 12], b ^ expanded[at - 11],
                                        c ^ expanded[at - 10], d ^ expanded[at - 9]]
        self.keys = [expanded[i * 4:i * 4 + 4] for i in range(12)]

    def _block(self, value):
        rows = [list(value[i * 4:i * 4 + 4]) for i in range(4)]
        con, keys, box = self.con, self.keys, self.box

        def add_con(offset):
            for i in range(4):
                for j in range(4):
                    rows[i][j] ^= keys[offset + i][con[j]]

        def xt(value):
            return ((value << 1) ^ (0x1b if value & 128 else 0)) & 255

        add_con(0)
        for round_number in (1, 2):
            rows = [[box[value] for value in row] for row in rows]
            rows = [rows[con[i]][:] for i in range(4)]
            flat = [value for row in rows for value in row]
            rows = [[flat[self.order[i * 4 + j]] for j in range(4)] for i in range(4)]
            if round_number == 1:
                rows = [[row[con[j]] for j in range(4)] for row in rows]
                for i in range(4):
                    t = rows[0][i] ^ rows[1][i] ^ rows[2][i] ^ rows[3][i]
                    u = rows[0][i]
                    rows[0][i] ^= t ^ xt(rows[0][i] ^ rows[1][i])
                    rows[1][i] ^= t ^ xt(rows[1][i] ^ rows[2][i])
                    rows[2][i] ^= t ^ xt(rows[2][i] ^ rows[3][i])
                    rows[3][i] ^= t ^ xt(rows[3][i] ^ u)
            add_con(round_number * 4)
        for i in range(4):
            for j in range(4):
                rows[i][j] ^= keys[4 + i][j]
        return bytes(value for row in rows for value in row)

    def encrypt(self, source, iv):
        if len(source) < 248 or len(iv) != 16:
            raise ValueError("Invalid AesV3 input length")
        wire, compact = self.wire, self.compact
        plain = bytearray(32)
        for i in range(31):
            a = i * 8
            value = 0
            for j in range(8):
                value |= ((source[a + j] >> wire[j]) & 1) << compact[j]
            plain[i] = value
        plain[31] = 1
        first = self._block(bytes(a ^ b for a, b in zip(plain[:16], iv)))
        key = first + self._block(bytes(a ^ b for a, b in zip(plain[16:], first)))
        out = bytearray(source)
        for i in range(31):
            a, k = i * 8, key[i]
            for j in range(8):
                bit = wire[j]
                out[a + j] = ((out[a + j] & ~(1 << bit) & 255)
                              | (((k >> compact[j]) & 1) << bit))
        return bytes((key[-1],)) + out
