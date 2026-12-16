# SPDX-License-Identifier: GPL-3.0-only
"""Hongguo URL/key decoding and bounded, random-access MP4 decryption.

Ported from N3urda/hongguoTV's Kotlin MediaCrypto (itself adapted from
drpys 22261ad). AES is provided by the native PyCryptodome extension when
available, and otherwise by the bundled pure-Python ``aes_sw`` module so the
add-on runs on Kodi images that lack ``script.module.pycryptodome`` (e.g.
CoreELEC).  Video-sized payloads are processed by whichever backend is present.
"""

import base64
import binascii
import hashlib
import struct
from bisect import bisect_right
from dataclasses import dataclass, field
from typing import Optional, Tuple

try:
    from Cryptodome.Cipher import AES
except (ImportError, OSError):
    try:
        from Crypto.Cipher import AES
    except (ImportError, OSError):
        # Bundled pure-Python AES so the add-on works even when the optional
        # script.module.pycryptodome add-on is unavailable (e.g. on CoreELEC).
        from .aes_sw import AES


MAX_HEADER = 8 * 1024 * 1024
MAX_ENTRIES = 200000
MAX_OFFSET = (1 << 63) - 1
_URL_CONSTANTS = bytes.fromhex(
    "4dd4c2e6b83162090e52b3c7a6733ba41cb2462b829ab58a196b39db57177524"
    "f49baf7f08e8d68d26a72e37c1a95a2f1f05a51892aef2949732b62a38aadd58"
)


def _native_aes():
    if AES is None:
        raise OSError("缺少 AES 组件，请重启 Kodi 或在设置中运行诊断")
    return AES


def aes_available() -> bool:
    """Check that a native AES backend can actually create and run a cipher."""
    try:
        native = _native_aes()
        probe = native.new(b"\x00" * 16, native.MODE_CTR, nonce=b"", initial_value=0)
        return len(probe.decrypt(b"\x00" * 16)) == 16
    except (ImportError, OSError, ValueError, AttributeError):
        return False


def _decode64(value):
    try:
        raw = value.encode("ascii")
        return base64.b64decode(raw + b"=" * (-len(raw) % 4), altchars=b"-_", validate=True)
    except (AttributeError, UnicodeError, ValueError, binascii.Error) as exc:
        raise ValueError("加密数据不是有效的 Base64") from exc


def derive_key(value: str) -> bytes:
    raw = _decode64(value)
    if len(raw) < 3:
        raise ValueError("内容密钥格式异常")
    length = min(len(raw) - (raw[0] ^ raw[1] ^ raw[2]) + 47, len(raw) - 1)
    if length < 33:
        raise ValueError("内容密钥长度异常")
    work = bytearray(raw[1:1 + length])
    a, b = 85, 246
    for index, old in enumerate(work):
        previous = a if index & 1 else b
        if index & 1:
            a = old
        else:
            b = old
        work[index] = (-21 - bin(index).count("1") + (previous ^ old)) & 255
    try:
        text = bytes(work[1:33]).decode("ascii")
    except UnicodeError as exc:
        raise ValueError("内容密钥格式异常") from exc
    # Mirror the upstream (Java) rule: lower-case and require 32 hex digits.
    lowered = text.lower()
    if len(lowered) != 32 or any(c not in "0123456789abcdef" for c in lowered):
        raise ValueError("内容密钥格式异常")
    return bytes.fromhex(lowered)


def decrypt_url(value: str, seed: bytes) -> str:
    raw = _decode64(value)
    if len(raw) < 20 or raw[0] != 0xA8 or raw[2:4] != b"\x01\x00":
        raise ValueError("播放地址加密格式异常")
    digest = hashlib.sha512(hashlib.sha512(bytes(seed)).digest() + _URL_CONSTANTS).digest()
    native = _native_aes()
    payload = raw[4:4 + ((len(raw) - 4) // 16) * 16]
    decoded = native.new(digest[:16], native.MODE_CBC, iv=digest[16:32]).decrypt(payload)
    end = len(decoded)
    padding = decoded[-1]
    if 1 <= padding <= 16 and padding <= end:
        end -= padding
    return decoded[:end].rstrip(b"\x00").decode("utf-8")


@dataclass(frozen=True)
class Sample:
    start: int
    end: int
    iv: bytes
    encrypted_offset: int = 0

    def __post_init__(self):
        if (self.start < 0 or self.end <= self.start or self.end > MAX_OFFSET
                or self.encrypted_offset < 0 or len(self.iv) != 16):
            raise ValueError("加密样本范围异常")
        object.__setattr__(self, "iv", bytes(self.iv))


@dataclass(frozen=True)
class Prepared:
    header: bytes
    samples: Tuple[Sample, ...]
    _ends: Tuple[int, ...] = field(init=False, repr=False, compare=False)

    def __post_init__(self):
        samples = tuple(self.samples)
        if len(samples) > MAX_ENTRIES:
            raise OSError("加密样本数量过大")
        if any(a.end > b.start for a, b in zip(samples, samples[1:])):
            raise OSError("视频样本重叠或顺序异常")
        object.__setattr__(self, "header", bytes(self.header))
        object.__setattr__(self, "samples", samples)
        object.__setattr__(self, "_ends", tuple(sample.end for sample in samples))


@dataclass(frozen=True)
class _Box:
    start: int
    end: int
    body: int
    kind: bytes


def _uint(data, at, width, limit):
    if at < 0 or at + width > limit or limit > len(data):
        raise OSError("视频索引越界或截断")
    return int.from_bytes(data[at:at + width], "big")


def _u32(data, at, limit):
    return _uint(data, at, 4, limit)


def _count(data, at, limit):
    value = _u32(data, at, limit)
    if value > MAX_ENTRIES:
        raise OSError("视频索引数量过大")
    return value


def _box(data, at, limit):
    if at < 0 or at + 8 > limit or limit > len(data):
        raise OSError("视频索引不完整")
    size = _u32(data, at, limit)
    width = 8
    if size == 1:
        size = _uint(data, at + 8, 8, limit)
        width = 16
    elif size == 0:
        size = limit - at
    if size < width or size > limit - at:
        raise OSError("视频容器区段越界")
    return _Box(at, at + size, at + width, data[at + 4:at + 8])


def _children(data, parent):
    at = parent.body
    while at < parent.end:
        child = _box(data, at, parent.end)
        yield child
        at = child.end


def _child(data, parent, kind):
    for child in _children(data, parent):
        if child.kind == kind:
            return child
    return None


def _sample_entries(data, stsd):
    if stsd is None:
        return []
    count = _count(data, stsd.body + 4, stsd.end)
    at = stsd.body + 8
    entries = []
    for _ in range(count):
        entry = _box(data, at, stsd.end)
        entries.append(entry)
        at = entry.end
    if at != stsd.end:
        raise OSError("视频编码描述长度异常")
    return entries


def _restore_codecs(data, header, entries):
    for entry in entries:
        if entry.kind not in (b"encv", b"enca"):
            continue
        if entry.kind == b"encv":
            child_start = entry.body + 78
        else:
            version = _uint(data, entry.body + 8, 2, entry.end)
            if version not in (0, 1, 2):
                raise OSError("不支持的加密音频格式")
            child_start = entry.body + {0: 28, 1: 44, 2: 64}[version]
        if child_start > entry.end:
            raise OSError("视频编码描述截断")
        sinf = _child(data, _Box(entry.start, entry.end, child_start, entry.kind), b"sinf")
        if sinf is None:
            raise OSError("原始编码格式缺失")
        frma = _child(data, sinf, b"frma")
        if frma is None or frma.body + 4 != frma.end:
            raise OSError("原始编码格式无效")
        original = data[frma.body:frma.end]
        if any(c < 32 or c > 126 for c in original) or original in (b"encv", b"enca"):
            raise OSError("原始编码标记无效")
        header[entry.start + 4:entry.start + 8] = original
        header[sinf.start + 4:sinf.start + 8] = b"free"
        header[sinf.body:sinf.end] = b"\x00" * (sinf.end - sinf.body)


def header_end(first: bytes, total: int) -> int:
    """Read the faststart index extent without trusting an unbounded box size."""
    if len(first) < 16 or first[4:8] != b"ftyp" or total < len(first):
        raise OSError("不支持的视频容器")
    ftyp = _box(first, 0, len(first))
    at = ftyp.end
    if at + 8 > len(first) or first[at + 4:at + 8] != b"moov":
        raise OSError("视频索引不在文件开头")
    size = _u32(first, at, len(first))
    width = 8
    if size == 1:
        size = _uint(first, at + 8, 8, len(first))
        width = 16
    elif size == 0:
        size = total - at
    end = at + size
    if size < width or end > total or end > MAX_HEADER:
        raise OSError("视频索引大小异常")
    return end


def _key_bytes(key):
    if not isinstance(key, (bytes, bytearray, memoryview)) or len(key) != 16:
        raise ValueError("内容密钥必须为 16 字节")
    return bytes(key)


def prepare(data: bytes, key: Optional[bytes]) -> Prepared:
    """Restore codec entries and build CENC byte spans; retain absolute offsets."""
    data = bytes(data)
    if key is None:
        return Prepared(data, ())
    _key_bytes(key)
    if len(data) > MAX_HEADER:
        raise OSError("视频索引大小异常")
    ftyp = _box(data, 0, len(data))
    if ftyp.kind != b"ftyp":
        raise OSError("不支持的视频容器")
    moov = _box(data, ftyp.end, len(data))
    if moov.kind != b"moov":
        raise OSError("视频索引不在文件开头")
    header = bytearray(data)
    samples = []
    encrypted_tracks = 0
    for track in _children(data, moov):
        if track.kind != b"trak":
            continue
        container = track
        for name in (b"mdia", b"minf", b"stbl"):
            container = _child(data, container, name)
            if container is None:
                break
        if container is None:
            continue
        boxes = {item.kind: item for item in _children(data, container)}
        entries = _sample_entries(data, boxes.get(b"stsd"))
        is_encrypted = any(entry.kind in (b"encv", b"enca") for entry in entries)
        saiz = boxes.get(b"saiz")
        if saiz is None:
            if is_encrypted:
                raise OSError("视频加密索引缺失")
            continue
        encrypted_tracks += 1
        try:
            saio, stsz, stsc = (boxes[name] for name in (b"saio", b"stsz", b"stsc"))
            chunks = boxes.get(b"stco") or boxes[b"co64"]
        except KeyError as exc:
            raise OSError("视频样本或加密索引缺失") from exc

        n = _count(data, stsz.body + 8, stsz.end)
        default_size = _u32(data, stsz.body + 4, stsz.end)
        if not default_size and stsz.body + 12 + n * 4 > stsz.end:
            raise OSError("样本索引截断")
        sizes = [default_size or _u32(data, stsz.body + 12 + i * 4, stsz.end) for i in range(n)]
        chunk_count = _count(data, chunks.body + 4, chunks.end)
        width = 8 if chunks.kind == b"co64" else 4
        if chunks.body + 8 + chunk_count * width > chunks.end:
            raise OSError("块偏移截断")
        offsets = [_uint(data, chunks.body + 8 + i * width, width, chunks.end) for i in range(chunk_count)]
        entry_count = _count(data, stsc.body + 4, stsc.end)
        if not entry_count or stsc.body + 8 + entry_count * 12 > stsc.end:
            raise OSError("块索引截断")
        mapping = [struct.unpack_from(">III", data, stsc.body + 8 + i * 12) for i in range(entry_count)]
        if (mapping[0][0] != 1 or any(not per_chunk or not description for _, per_chunk, description in mapping)
                or any(a[0] >= b[0] for a, b in zip(mapping, mapping[1:]))
                or mapping[-1][0] > chunk_count):
            raise OSError("块索引映射异常")

        # Auxiliary-info flags add an eight-byte type/parameter pair.
        size_base = saiz.body + 4 + (8 if _u32(data, saiz.body, saiz.end) & 1 else 0)
        aux_default = _uint(data, size_base, 1, saiz.end)
        aux_count = _count(data, size_base + 1, saiz.end)
        if aux_count != n or (not aux_default and size_base + 5 + n > saiz.end):
            raise OSError("辅助索引数量不一致")
        aux_sizes = [aux_default or data[size_base + 5 + i] for i in range(n)]
        offset_flags = _u32(data, saio.body, saio.end)
        version = offset_flags >> 24
        if version not in (0, 1):
            raise OSError("不支持的辅助索引版本")
        offset_base = saio.body + 4 + (8 if offset_flags & 1 else 0)
        offset_width = 8 if version == 1 else 4
        if _count(data, offset_base, saio.end) != 1:
            raise OSError("不支持的辅助索引布局")
        aux = _uint(data, offset_base + 4, offset_width, saio.end)
        if aux + sum(aux_sizes) > len(data):
            raise OSError("辅助数据超出索引范围")

        sample_index, mapping_index = 0, 0
        for chunk, position in enumerate(offsets, 1):
            while mapping_index + 1 < len(mapping) and mapping[mapping_index + 1][0] <= chunk:
                mapping_index += 1
            per_chunk = mapping[mapping_index][1]
            if per_chunk > n - sample_index:
                raise OSError("样本与块数量不一致")
            for _ in range(per_chunk):
                length, aux_size = sizes[sample_index], aux_sizes[sample_index]
                if length <= 0 or position + length > MAX_OFFSET or aux_size < 8:
                    raise OSError("样本索引异常")
                iv = data[aux:aux + 8] + b"\x00" * 8
                if aux_size == 8:
                    samples.append(Sample(position, position + length, iv))
                else:
                    if aux_size < 10:
                        raise OSError("不支持的加密样本格式")
                    subs = _uint(data, aux + 8, 2, aux + aux_size)
                    if aux_size != 10 + subs * 6:
                        raise OSError("加密子样本索引异常")
                    offset, encrypted = position, 0
                    for sub in range(subs):
                        at = aux + 10 + sub * 6
                        clear = _uint(data, at, 2, aux + aux_size)
                        size = _u32(data, at + 2, aux + aux_size)
                        offset += clear
                        if offset + size > position + length:
                            raise OSError("加密子样本越界")
                        if size:
                            samples.append(Sample(offset, offset + size, iv, encrypted))
                        encrypted += size
                        offset += size
                    if offset != position + length:
                        raise OSError("加密子样本长度异常")
                if len(samples) > MAX_ENTRIES:
                    raise OSError("加密样本数量过大")
                position += length
                aux += aux_size
                sample_index += 1
        if sample_index != n:
            raise OSError("视频样本不完整")
        _restore_codecs(data, header, entries)
    if encrypted_tracks and not samples:
        raise OSError("视频加密索引不可用")
    if samples:
        _native_aes()
    return Prepared(bytes(header), tuple(sorted(samples, key=lambda sample: sample.start)))


def decrypt(data: bytes, start: int, key: Optional[bytes], prepared: Prepared) -> bytes:
    if start < 0:
        raise ValueError("分段起点不能为负数")
    result = bytearray(data)
    end = start + len(result)
    if start < len(prepared.header):
        patched_end = min(end, len(prepared.header))
        result[:patched_end - start] = prepared.header[start:patched_end]
    if key is None or not prepared.samples or not result:
        return bytes(result)
    key = _key_bytes(key)
    native = _native_aes()
    first = bisect_right(prepared._ends, start)
    for index in range(first, len(prepared.samples)):
        sample = prepared.samples[index]
        if sample.start >= end:
            break
        begin, stop = max(start, sample.start), min(end, sample.end)
        if begin >= stop:
            continue
        relative = begin - sample.start + sample.encrypted_offset
        skip = relative % 16
        counter = (int.from_bytes(sample.iv, "big") + relative // 16) & ((1 << 128) - 1)
        cipher = native.new(key, native.MODE_CTR, nonce=b"", initial_value=counter)
        if skip:
            cipher.decrypt(b"\x00" * skip)
        result[begin - start:stop - start] = cipher.decrypt(bytes(result[begin - start:stop - start]))
    return bytes(result)
