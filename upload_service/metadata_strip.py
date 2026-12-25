"""업로드 원본에서 촬영 위치·시각·기기 같은 부가 정보를 뺀다.

다시 압축하지 않고 컨테이너 구조만 고쳐 화질과 색(ICC)을 그대로 둔다. 남길 것을 정해 두고 나머지를
버리므로, 모르는 블록에 든 정보도 남지 않는다. 구조를 끝까지 읽지 못하면 원본을 저장하지 않도록
InvalidImageError 를 낸다. 화면에 필요한 회전 값은 호출하는 쪽이 넘겨 다시 넣는다.
"""

from __future__ import annotations

import struct
import zlib

from .errors import InvalidImageError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 그림·색·애니메이션에 필요한 청크만 남긴다. eXIf·tEXt·zTXt·iTXt·tIME 과 모르는 청크는 버린다.
_PNG_KEEP = frozenset(
    b"IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB iCCP cICP mDCV cLLI sBIT bKGD hIST pHYs sPLT acTL fcTL fdAT".split()
)
_WEBP_KEEP = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"})
_WEBP_EXIF_FLAG, _WEBP_XMP_FLAG = 0x08, 0x04
_GIF_KEEP_APPLICATIONS = frozenset({b"NETSCAPE2.0", b"ANIMEXTS1.0", b"ICCRGBG1012"})
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
# 픽셀 해석에 필요한 태그. 설명·작성자·날짜·기기·XMP·IPTC·EXIF·GPS 와 모르는 태그는 버린다.
_TIFF_KEEP = frozenset(
    {254, 255, 256, 257, 258, 259, 262, 263, 264, 265, 266, 273, 274, 277, 278, 279, 280, 281, 282, 283,
     284, 290, 291, 292, 293, 296, 301, 317, 318, 319, 320, 321, 322, 323, 324, 325, 332, 334, 336, 338,
     339, 340, 341, 347, 529, 530, 531, 532, 34675}
)
_TIFF_CHILD_IFDS = frozenset({330, 34665, 34853, 40965})


def strip_metadata(data: bytes, content_type: str, orientation: int = 1) -> bytes:
    stripper = _STRIPPERS.get(content_type)
    if stripper is None:
        raise InvalidImageError(f"Unsupported content type: {content_type}")
    try:
        return stripper(data, orientation if orientation in range(2, 9) else 1)
    except (IndexError, struct.error, ValueError) as exc:
        if isinstance(exc, InvalidImageError):
            raise
        raise InvalidImageError("Unable to read uploaded image structure") from exc


def _orientation_tiff(orientation: int) -> bytes:
    return b"MM\x00\x2a" + struct.pack(">IHHHIHHI", 8, 1, 274, 3, 1, orientation, 0, 0)


def _strip_jpeg(data: bytes, orientation: int) -> bytes:
    if data[:2] != b"\xff\xd8":
        raise InvalidImageError("Invalid JPEG header")
    exif = b""
    if orientation != 1:
        payload = b"Exif\x00\x00" + _orientation_tiff(orientation)
        exif = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    header: list[bytes] = []
    body: list[bytes] = []
    position = 2
    has_scan = False
    while position < len(data) or not has_scan:
        if data[position] != 0xFF:
            raise InvalidImageError("Invalid JPEG marker")
        while data[position] == 0xFF:
            position += 1
        marker = data[position]
        position += 1
        if marker == 0xD9:
            # 끝 표시 뒤에 붙은 동영상·두 번째 사진·제조사 정보는 버린다.
            break
        if marker in {0x00, 0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            raise InvalidImageError("Unexpected JPEG marker")
        length = struct.unpack_from(">H", data, position)[0]
        end = position + length
        if length < 2 or end > len(data):
            raise InvalidImageError("Truncated JPEG segment")
        payload = data[position + 2:end]
        segment = bytes((0xFF, marker)) + data[position:end]
        position = end
        if marker == 0xE0:
            # JFIF 머리말은 앞 14바이트만 필요하다. 뒤에는 미리보기 사진이 들어갈 수 있다.
            if payload.startswith(b"JFIF\x00") and len(payload) >= 14:
                jfif = payload[:12] + b"\x00\x00"
                header.append(b"\xff\xe0" + struct.pack(">H", len(jfif) + 2) + jfif)
        elif marker == 0xE2 and payload.startswith(b"ICC_PROFILE\x00"):
            body.append(segment)
        elif marker == 0xEE and payload.startswith(b"Adobe") and len(payload) == 12:
            body.append(segment)
        elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
            continue
        else:
            body.append(segment)
        if marker == 0xDA:
            has_scan = True
            end = _jpeg_scan_end(data, position)
            body.append(data[position:end])
            position = end
    return b"".join((b"\xff\xd8", *header, exif, *body, b"\xff\xd9"))


def _jpeg_scan_end(data: bytes, position: int) -> int:
    while True:
        position = data.find(b"\xff", position)
        if position < 0 or position + 1 == len(data):
            # 끝 표시가 빠진 사진도 디코더가 읽으므로 받는다. 남은 것은 모두 그림 데이터다.
            return len(data)
        following = data[position + 1]
        if following == 0x00 or 0xD0 <= following <= 0xD7:
            position += 2
        elif following == 0xFF:
            position += 1
        else:
            return position


def _strip_png(data: bytes, orientation: int) -> bytes:
    if data[:8] != _PNG_SIGNATURE:
        raise InvalidImageError("Invalid PNG header")
    output = [_PNG_SIGNATURE]
    position = 8
    while True:
        length = struct.unpack_from(">I", data, position)[0]
        end = position + 12 + length
        kind = data[position + 4:position + 8]
        if end > len(data):
            raise InvalidImageError("Truncated PNG chunk")
        if kind in _PNG_KEEP:
            output.append(data[position:end])
        elif not kind[0] & 0x20:
            raise InvalidImageError("Unsupported PNG chunk")
        if kind == b"IHDR" and orientation != 1:
            payload = _orientation_tiff(orientation)
            output.append(
                struct.pack(">I", len(payload)) + b"eXIf" + payload
                + struct.pack(">I", zlib.crc32(b"eXIf" + payload))
            )
        if kind == b"IEND":
            return b"".join(output)
        position = end


def _riff_chunks(data: bytes, position: int, limit: int):
    while position < limit:
        size = struct.unpack_from("<I", data, position + 4)[0]
        end = position + 8 + size
        if end > limit:
            raise InvalidImageError("Truncated WebP chunk")
        yield data[position:position + 4], data[position + 8:end]
        position = end + (size & 1)


def _riff_chunk(kind: bytes, payload: bytes) -> bytes:
    return kind + struct.pack("<I", len(payload)) + payload + b"\x00" * (len(payload) & 1)


def _strip_webp(data: bytes, orientation: int) -> bytes:
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise InvalidImageError("Invalid WebP header")
    limit = 8 + struct.unpack_from("<I", data, 4)[0]
    if limit > len(data):
        raise InvalidImageError("Truncated WebP file")
    chunks: list[bytes] = []
    extended = False
    for kind, payload in _riff_chunks(data, 12, limit):
        if kind not in _WEBP_KEEP:
            continue
        if kind == b"VP8X":
            extended = True
            flags = payload[0] & ~(_WEBP_EXIF_FLAG | _WEBP_XMP_FLAG)
            if orientation != 1:
                flags |= _WEBP_EXIF_FLAG
            payload = bytes((flags,)) + payload[1:]
        elif kind == b"ANMF":
            # 애니메이션 프레임은 앞 16바이트가 위치·시간이고 뒤에 다시 청크가 이어진다.
            payload = payload[:16] + b"".join(
                _riff_chunk(inner, value)
                for inner, value in _riff_chunks(payload, 16, len(payload))
                if inner in {b"ALPH", b"VP8 ", b"VP8L"}
            )
        chunks.append(_riff_chunk(kind, payload))
    # 회전 값은 VP8X 가 있는 확장 형식에만 들어 있을 수 있다.
    if orientation != 1 and extended:
        chunks.append(_riff_chunk(b"EXIF", _orientation_tiff(orientation)))
    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + struct.pack("<I", len(body)) + body


def _gif_subblocks_end(data: bytes, position: int) -> int:
    while data[position]:
        position += data[position] + 1
    return position + 1


def _strip_gif(data: bytes, _orientation: int) -> bytes:
    if data[:6] not in {b"GIF87a", b"GIF89a"}:
        raise InvalidImageError("Invalid GIF header")
    position = 13 + (3 << ((data[10] & 7) + 1) if data[10] & 0x80 else 0)
    output = [data[:position]]
    while True:
        start = position
        kind = data[position]
        if kind == 0x3B:
            return b"".join((*output, b"\x3b"))
        if kind == 0x2C:
            flags = data[position + 9]
            position += 10 + (3 << ((flags & 7) + 1) if flags & 0x80 else 0)
            position = _gif_subblocks_end(data, position + 1)
            keep = True
        elif kind == 0x21:
            label = data[position + 1]
            position = _gif_subblocks_end(data, position + 2)
            keep = label == 0xF9 or (
                label == 0xFF and data[start + 3:start + 14] in _GIF_KEEP_APPLICATIONS
            )
        else:
            raise InvalidImageError("Invalid GIF block")
        if position > len(data):
            raise InvalidImageError("Truncated GIF block")
        if keep:
            output.append(data[start:position])


def _strip_tiff(data: bytes, _orientation: int) -> bytes:
    """태그 목록과 값을 제자리에서 지운다. 그림 데이터의 위치는 바뀌지 않는다."""
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if order is None or struct.unpack_from(order + "H", data, 2)[0] != 42:
        raise InvalidImageError("Unsupported TIFF header")
    output = bytearray(data)
    seen: set[int] = set()

    def clean(offset: int, *, keep_image: bool) -> None:
        while offset:
            if offset in seen:
                raise InvalidImageError("Repeated TIFF directory")
            seen.add(offset)
            count = struct.unpack_from(order + "H", data, offset)[0]
            end = offset + 2 + count * 12
            following = struct.unpack_from(order + "I", data, end)[0]
            kept: list[bytes] = []
            for index in range(count):
                start = offset + 2 + index * 12
                tag, kind, amount = struct.unpack_from(order + "HHI", data, start)
                if keep_image and tag in _TIFF_KEEP:
                    kept.append(data[start:start + 12])
                    continue
                size = _TIFF_TYPE_SIZES.get(kind, 0) * amount
                value = start + 8 if size <= 4 else struct.unpack_from(order + "I", data, start + 8)[0]
                if size == 0 or value + size > len(data):
                    raise InvalidImageError("Invalid TIFF tag value")
                if tag in _TIFF_CHILD_IFDS:
                    if kind not in {4, 13}:
                        raise InvalidImageError("Invalid TIFF directory pointer")
                    for child in struct.unpack_from(f"{order}{amount}I", data, value):
                        clean(child, keep_image=False)
                output[value:value + size] = bytes(size)
            directory = b"".join(kept)
            tail = struct.pack(order + "I", following if keep_image else 0)
            output[offset:end + 4] = (
                struct.pack(order + "H", len(kept)) + directory + tail
            ).ljust(end + 4 - offset, b"\x00")
            offset = following

    clean(struct.unpack_from(order + "I", data, 4)[0], keep_image=True)
    return bytes(output)


def _iso_boxes(data: bytes, position: int, limit: int):
    while position < limit:
        size, kind = struct.unpack_from(">I4s", data, position)
        header = 8
        if size == 1:
            size, header = struct.unpack_from(">Q", data, position + 8)[0], 16
        elif size == 0:
            size = limit - position
        if size < header or position + size > limit:
            raise InvalidImageError("Invalid HEIC box")
        yield kind, position, position + header, position + size
        position += size


def _strip_heic(data: bytes, _orientation: int) -> bytes:
    """EXIF·XMP 항목의 내용을 제자리에서 비운다. 회전은 별도 속성(irot)이라 그대로 남는다."""
    output = bytearray(data)
    meta_found = False
    for kind, start, body, end in _iso_boxes(data, 0, len(data)):
        if kind == b"meta":
            meta_found = True
            _blank_heic_items(data, output, body + 4, end)
        elif kind not in {b"ftyp", b"mdat", b"free", b"skip"}:
            # 연속 촬영·동영상(moov)과 제조사 전용 상자는 안을 확인할 수 없다.
            raise InvalidImageError("Unsupported HEIC structure")
        elif kind in {b"free", b"skip"}:
            output[body:end] = bytes(end - body)
    if not meta_found:
        raise InvalidImageError("Missing HEIC metadata box")
    return bytes(output)


def _blank_heic_items(data: bytes, output: bytearray, start: int, limit: int) -> None:
    boxes = {kind: (body, end) for kind, _, body, end in _iso_boxes(data, start, limit)}
    if b"iinf" not in boxes or b"iloc" not in boxes:
        raise InvalidImageError("Missing HEIC item tables")
    body, end = boxes[b"iinf"]
    private: set[int] = set()
    for kind, _, entry, _ in _iso_boxes(data, body + (6 if data[body] == 0 else 8), end):
        if kind != b"infe" or data[entry] not in {2, 3}:
            raise InvalidImageError("Unsupported HEIC item entry")
        wide = data[entry] == 3
        item_id = struct.unpack_from(">I" if wide else ">H", data, entry + 4)[0]
        item_type = data[entry + (10 if wide else 8):entry + (14 if wide else 12)]
        if item_type in {b"Exif", b"mime", b"uri "}:
            private.add(item_id)

    body, _ = boxes[b"iloc"]
    version = data[body]
    if version > 2:
        raise InvalidImageError("Unsupported HEIC location table")
    offset_size, length_size = data[body + 4] >> 4, data[body + 4] & 15
    base_size, index_size = data[body + 5] >> 4, data[body + 5] & 15 if version else 0
    position = body + 6

    def number(size: int) -> int:
        nonlocal position
        if position + size > len(data):
            raise InvalidImageError("Truncated HEIC location table")
        value = int.from_bytes(data[position:position + size], "big")
        position += size
        return value

    located: set[int] = set()
    for _ in range(number(4 if version == 2 else 2)):
        item_id = number(4 if version == 2 else 2)
        method = number(2) & 15 if version else 0
        number(2)
        base = number(base_size)
        for _ in range(number(2)):
            number(index_size)
            offset, length = base + number(offset_size), number(length_size)
            if item_id not in private:
                continue
            located.add(item_id)
            if method == 1 and b"idat" in boxes:
                area_start, area_end = boxes[b"idat"]
            elif method == 0:
                area_start, area_end = 0, len(data)
            else:
                raise InvalidImageError("Unsupported HEIC item location")
            first = area_start + offset
            # 길이 0 은 "끝까지"라는 뜻이라 그림까지 지울 수 있어 받지 않는다.
            if length == 0 or first + length > area_end:
                raise InvalidImageError("Invalid HEIC item range")
            output[first:first + length] = bytes(length)
    if located != private:
        raise InvalidImageError("Missing HEIC item location")


_STRIPPERS = {
    "image/jpeg": _strip_jpeg,
    "image/png": _strip_png,
    "image/webp": _strip_webp,
    "image/gif": _strip_gif,
    "image/tiff": _strip_tiff,
    "image/heic": _strip_heic,
}
