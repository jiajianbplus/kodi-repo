# SPDX-License-Identifier: GPL-3.0-only
"""Self-contained pure-Python AES used as a fallback when the optional
``pycryptodome`` add-on / module is unavailable (e.g. on CoreELEC).

This is a drop-in replacement for ``Cryptodome.Cipher.AES`` supporting the
modes the plugin actually uses:

* ``MODE_ECB``      (block only, used internally)
* ``MODE_CBC``      (encrypt / decrypt, full 16-byte blocks)
* ``MODE_CTR``      (streaming, ``nonce=b''`` + ``initial_value``)

The CTR implementation matches PyCryptodome's streaming semantics: keystream is
generated in 16-byte counter blocks, a partial block's remaining keystream is
buffered for the next call, and the counter only advances by whole blocks. This
matters because ``media_crypto`` relies on ``cipher.decrypt(b'\\x00' * skip)``
to advance the keystream by ``skip`` bytes before decrypting the real data.
"""

_MASK128 = (1 << 128) - 1

_SBOX = [
    0x63, 0x7c, 0x77, 0x7b, 0xf2, 0x6b, 0x6f, 0xc5, 0x30, 0x01, 0x67, 0x2b, 0xfe, 0xd7, 0xab, 0x76,
    0xca, 0x82, 0xc9, 0x7d, 0xfa, 0x59, 0x47, 0xf0, 0xad, 0xd4, 0xa2, 0xaf, 0x9c, 0xa4, 0x72, 0xc0,
    0xb7, 0xfd, 0x93, 0x26, 0x36, 0x3f, 0xf7, 0xcc, 0x34, 0xa5, 0xe5, 0xf1, 0x71, 0xd8, 0x31, 0x15,
    0x04, 0xc7, 0x23, 0xc3, 0x18, 0x96, 0x05, 0x9a, 0x07, 0x12, 0x80, 0xe2, 0xeb, 0x27, 0xb2, 0x75,
    0x09, 0x83, 0x2c, 0x1a, 0x1b, 0x6e, 0x5a, 0xa0, 0x52, 0x3b, 0xd6, 0xb3, 0x29, 0xe3, 0x2f, 0x84,
    0x53, 0xd1, 0x00, 0xed, 0x20, 0xfc, 0xb1, 0x5b, 0x6a, 0xcb, 0xbe, 0x39, 0x4a, 0x4c, 0x58, 0xcf,
    0xd0, 0xef, 0xaa, 0xfb, 0x43, 0x4d, 0x33, 0x85, 0x45, 0xf9, 0x02, 0x7f, 0x50, 0x3c, 0x9f, 0xa8,
    0x51, 0xa3, 0x40, 0x8f, 0x92, 0x9d, 0x38, 0xf5, 0xbc, 0xb6, 0xda, 0x21, 0x10, 0xff, 0xf3, 0xd2,
    0xcd, 0x0c, 0x13, 0xec, 0x5f, 0x97, 0x44, 0x17, 0xc4, 0xa7, 0x7e, 0x3d, 0x64, 0x5d, 0x19, 0x73,
    0x60, 0x81, 0x4f, 0xdc, 0x22, 0x2a, 0x90, 0x88, 0x46, 0xee, 0xb8, 0x14, 0xde, 0x5e, 0x0b, 0xdb,
    0xe0, 0x32, 0x3a, 0x0a, 0x49, 0x06, 0x24, 0x5c, 0xc2, 0xd3, 0xac, 0x62, 0x91, 0x95, 0xe4, 0x79,
    0xe7, 0xc8, 0x37, 0x6d, 0x8d, 0xd5, 0x4e, 0xa9, 0x6c, 0x56, 0xf4, 0xea, 0x65, 0x7a, 0xae, 0x08,
    0xba, 0x78, 0x25, 0x2e, 0x1c, 0xa6, 0xb4, 0xc6, 0xe8, 0xdd, 0x74, 0x1f, 0x4b, 0xbd, 0x8b, 0x8a,
    0x70, 0x3e, 0xb5, 0x66, 0x48, 0x03, 0xf6, 0x0e, 0x61, 0x35, 0x57, 0xb9, 0x86, 0xc1, 0x1d, 0x9e,
    0xe1, 0xf8, 0x98, 0x11, 0x69, 0xd9, 0x8e, 0x94, 0x9b, 0x1e, 0x87, 0xe9, 0xce, 0x55, 0x28, 0xdf,
    0x8c, 0xa1, 0x89, 0x0d, 0xbf, 0xe6, 0x42, 0x68, 0x41, 0x99, 0x2d, 0x0f, 0xb0, 0x54, 0xbb, 0x16,
]
_INV_SBOX = [0] * 256
for _i, _v in enumerate(_SBOX):
    _INV_SBOX[_v] = _i

_RCON = [0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1b, 0x36,
         0x6c, 0xd8, 0xab, 0x4d, 0x9a, 0x2f, 0x5e, 0xbc, 0x63, 0xc6, 0x97]


def _xtime(a):
    a <<= 1
    if a & 0x100:
        a ^= 0x11b
    return a & 0xff


def _gmul(a, b):
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p & 0xff


def _key_expansion(key):
    nk = len(key) // 4
    if nk not in (4, 6, 8):
        raise ValueError('AES key length must be 16, 24 or 32 bytes')
    nr = {4: 10, 6: 12, 8: 14}[nk]
    # w[r] = 4-byte word (one column of a round key)
    w = [list(key[i * 4:i * 4 + 4]) for i in range(nk)]
    for i in range(nk, 4 * (nr + 1)):
        temp = list(w[i - 1])
        if i % nk == 0:
            temp = temp[1:] + temp[:1]          # RotWord
            temp = [_SBOX[b] for b in temp]     # SubWord
            temp[0] ^= _RCON[i // nk]
        elif nk > 6 and i % nk == 4:
            temp = [_SBOX[b] for b in temp]
        prev = w[i - nk]
        w.append([temp[j] ^ prev[j] for j in range(4)])
    # round_keys[r] = 4 columns (words) of round r
    round_keys = [w[r * 4:(r + 1) * 4] for r in range(nr + 1)]
    return round_keys, nr


def _add_round_key(state, rk):
    # state[r][c] ^= round_key column c, row r
    for c in range(4):
        col = rk[c]
        for r in range(4):
            state[r][c] ^= col[r]


def _sub_bytes(state, inv=False):
    box = _INV_SBOX if inv else _SBOX
    for r in range(4):
        for c in range(4):
            state[r][c] = box[state[r][c]]


def _shift_rows(state, inv=False):
    # Rows are left-shifted during encryption and right-shifted during decryption.
    for r in range(1, 4):
        row = state[r]
        if inv:
            state[r] = row[-r:] + row[:-r]   # right shift by r
        else:
            state[r] = row[r:] + row[:r]     # left shift by r


def _mix_columns(state, inv=False):
    for c in range(4):
        a = [state[r][c] for r in range(4)]
        if inv:
            state[0][c] = _gmul(a[0], 14) ^ _gmul(a[1], 11) ^ _gmul(a[2], 13) ^ _gmul(a[3], 9)
            state[1][c] = _gmul(a[0], 9) ^ _gmul(a[1], 14) ^ _gmul(a[2], 11) ^ _gmul(a[3], 13)
            state[2][c] = _gmul(a[0], 13) ^ _gmul(a[1], 9) ^ _gmul(a[2], 14) ^ _gmul(a[3], 11)
            state[3][c] = _gmul(a[0], 11) ^ _gmul(a[1], 13) ^ _gmul(a[2], 9) ^ _gmul(a[3], 14)
        else:
            state[0][c] = _gmul(a[0], 2) ^ _gmul(a[1], 3) ^ a[2] ^ a[3]
            state[1][c] = a[0] ^ _gmul(a[1], 2) ^ _gmul(a[2], 3) ^ a[3]
            state[2][c] = a[0] ^ a[1] ^ _gmul(a[2], 2) ^ _gmul(a[3], 3)
            state[3][c] = _gmul(a[0], 3) ^ a[1] ^ a[2] ^ _gmul(a[3], 2)


def _block_encrypt(block, round_keys, nr):
    state = [[block[c * 4 + r] for c in range(4)] for r in range(4)]
    _add_round_key(state, round_keys[0])
    for rnd in range(1, nr):
        _sub_bytes(state)
        _shift_rows(state)
        _mix_columns(state)
        _add_round_key(state, round_keys[rnd])
    _sub_bytes(state)
    _shift_rows(state)
    _add_round_key(state, round_keys[nr])
    return bytes(state[r][c] for c in range(4) for r in range(4))


def _block_decrypt(block, round_keys, nr):
    state = [[block[c * 4 + r] for c in range(4)] for r in range(4)]
    _add_round_key(state, round_keys[nr])
    for rnd in range(nr - 1, 0, -1):
        _shift_rows(state, inv=True)
        _sub_bytes(state, inv=True)
        _add_round_key(state, round_keys[rnd])
        _mix_columns(state, inv=True)
    _shift_rows(state, inv=True)
    _sub_bytes(state, inv=True)
    _add_round_key(state, round_keys[0])
    return bytes(state[r][c] for c in range(4) for r in range(4))


class _ECB:
    def __init__(self, key, nr, round_keys):
        self._nr = nr
        self._rk = round_keys

    def encrypt(self, data):
        if len(data) % 16:
            raise ValueError('AES data length must be a multiple of 16')
        return b''.join(_block_encrypt(data[i:i + 16], self._rk, self._nr)
                        for i in range(0, len(data), 16))

    def decrypt(self, data):
        if len(data) % 16:
            raise ValueError('AES data length must be a multiple of 16')
        return b''.join(_block_decrypt(data[i:i + 16], self._rk, self._nr)
                        for i in range(0, len(data), 16))


class _CBC:
    def __init__(self, key, iv, nr, round_keys, encrypt):
        if len(iv) != 16:
            raise ValueError('AES CBC requires a 16-byte IV')
        self._nr = nr
        self._rk = round_keys
        self._iv = bytearray(iv)
        self._encrypt = encrypt

    def encrypt(self, data):
        if len(data) % 16:
            raise ValueError('AES CBC data length must be a multiple of 16')
        out = bytearray()
        prev = self._iv
        for i in range(0, len(data), 16):
            block = bytes(a ^ b for a, b in zip(data[i:i + 16], prev))
            enc = _block_encrypt(block, self._rk, self._nr)
            out += enc
            prev = bytearray(enc)
        self._iv = prev
        return bytes(out)

    def decrypt(self, data):
        if len(data) % 16:
            raise ValueError('AES CBC data length must be a multiple of 16')
        out = bytearray()
        prev = self._iv
        for i in range(0, len(data), 16):
            block = data[i:i + 16]
            dec = _block_decrypt(block, self._rk, self._nr)
            out += bytes(a ^ b for a, b in zip(dec, prev))
            prev = bytearray(block)
        self._iv = prev
        return bytes(out)


class _CTR:
    """Streaming CTR matching PyCryptodome's keystream buffering semantics."""

    def __init__(self, key, initial_value, nr, round_keys):
        self._nr = nr
        self._rk = round_keys
        self._counter = int(initial_value) & _MASK128
        self._ks = b''

    def _fill(self, n):
        while len(self._ks) < n:
            block = self._counter.to_bytes(16, 'big')
            self._ks += _block_encrypt(block, self._rk, self._nr)
            self._counter = (self._counter + 1) & _MASK128

    def _stream(self, data):
        self._fill(len(data))
        ks = self._ks[:len(data)]
        self._ks = self._ks[len(data):]
        return bytes(d ^ k for d, k in zip(data, ks))

    def encrypt(self, data):
        return self._stream(data)

    def decrypt(self, data):
        return self._stream(data)


class AES:
    MODE_ECB = 1
    MODE_CBC = 2
    MODE_CTR = 6

    @classmethod
    def new(cls, key, mode, **kwargs):
        key = bytes(key)
        round_keys, nr = _key_expansion(key)
        if mode == cls.MODE_ECB:
            return _ECB(key, nr, round_keys)
        if mode == cls.MODE_CBC:
            iv = kwargs.get('iv')
            if iv is None:
                raise ValueError('CBC requires an IV')
            return _CBC(key, iv, nr, round_keys, mode == cls.MODE_CBC and True)
        if mode == cls.MODE_CTR:
            nonce = kwargs.get('nonce') or b''
            initial = int(kwargs.get('initial_value', 0) or 0)
            if nonce:
                # Build the 16-byte starting counter: fixed nonce (left) followed
                # by the counter value (right), as PyCryptodome does.
                prefix = nonce.ljust(16, b'\x00')[:16]
                ctr = int.from_bytes(prefix, 'big') + initial
            else:
                ctr = initial
            return _CTR(key, ctr, nr, round_keys)
        raise ValueError('unsupported AES mode')
