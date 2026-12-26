"""업로드 원본에서 촬영 위치·시각·기기 같은 부가 정보를 뺀다.

다시 압축하지 않고 컨테이너 구조만 고쳐 화질과 색(ICC)을 그대로 둔다. 남길 것을 정해 두고 나머지를
버리므로, 모르는 블록에 든 정보도 남지 않는다. 구조를 끝까지 읽지 못하면 원본을 저장하지 않도록
InvalidImageError 를 낸다. 화면에 필요한 회전 값은 호출하는 쪽이 넘겨 다시 넣는다. 색 프로필은 통째로
남기므로 그 안의 설명과 제조사 이름도 남는다.

기기와 편집기가 넣는 정보를 빼는 것이 목적이다. 압축된 그림 데이터와 HEIC 의 해독 설정(VPS·SPS·PPS)
안에 일부러 숨긴 내용은 PNG 만 확인한다. 다른 형식은 그림을 전부 풀어야 압축의 끝을 알 수 있어 그대로 옮긴다.
"""

from __future__ import annotations

import struct
import zlib
from bisect import bisect_right

from .errors import InvalidImageError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 그림·색·애니메이션에 필요한 청크만 남긴다. eXIf·tEXt·zTXt·iTXt·tIME 과 모르는 청크는 버린다.
_PNG_KEEP = frozenset(
    b"IHDR PLTE IDAT IEND tRNS gAMA cHRM sRGB cICP mDCV cLLI sBIT bKGD hIST pHYs acTL fcTL fdAT".split()
)
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
# 비월 주사(Adam7)의 단계별 시작 위치와 간격.
_PNG_PASSES = ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2))
# 색 프로필의 끝을 찾으려고 푸는 최대 크기. 실제 프로필은 몇 MB를 넘지 않는다.
_PNG_MAX_PROFILE_BYTES = 16 * 1024 * 1024
# 크기가 정해진 블록. 더 길면 뒤에 다른 내용이 붙은 것이다.
_PNG_SIZES = {
    b"IHDR": 13, b"IEND": 0, b"gAMA": 4, b"cHRM": 32, b"sRGB": 1, b"cICP": 4, b"mDCV": 24, b"cLLI": 8,
    b"pHYs": 9, b"acTL": 8, b"fcTL": 26,
}
_WEBP_SIZES = {b"VP8X": 10, b"ANIM": 6}
_HEIC_PROPERTY_SIZES = {
    b"ispe": 12, b"irot": 1, b"imir": 1, b"clap": 32, b"pasp": 8, b"rloc": 12, b"lsel": 2, b"clli": 4,
    b"mdcv": 24, b"amve": 8,
}
_WEBP_KEEP = frozenset({b"VP8 ", b"VP8L", b"VP8X", b"ALPH", b"ANIM", b"ANMF", b"ICCP"})
_WEBP_ICC_FLAG, _WEBP_EXIF_FLAG, _WEBP_XMP_FLAG = 0x20, 0x08, 0x04
_GIF_LOOP_APPLICATIONS = frozenset({b"NETSCAPE2.0", b"ANIMEXTS1.0"})
_GIF_COLOUR_PROFILE = b"ICCRGBG1012"
_TIFF_TYPE_SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
# 픽셀 해석에 필요한 태그. 설명·작성자·날짜·기기·XMP·IPTC·EXIF·GPS 와 모르는 태그는 버린다.
# 태그마다 쓸 수 있는 자료형과 값의 최대 개수. 개수가 0 이면 아래에서 따로 확인한다.
_TIFF_TAGS = {
    **dict.fromkeys((254, 255, 256, 257, 259, 262, 266, 274, 277, 278, 284, 292, 293, 296, 317, 322, 323, 332, 334, 531),
                    (frozenset({3, 4}), 1)),
    **dict.fromkeys((273, 279, 324, 325), (frozenset({3, 4}), 200_000)),
    **dict.fromkeys((258, 338, 339), (frozenset({3, 4}), 0)),
    **dict.fromkeys((282, 283), (frozenset({5}), 1)),
    318: (frozenset({5}), 2),
    319: (frozenset({5}), 6),
    320: (frozenset({3}), 0),
    529: (frozenset({5}), 3),
    530: (frozenset({3}), 2),
    532: (frozenset({5}), 6),
    34675: (frozenset({1, 7}), 0),
}
_TIFF_KEEP = frozenset(_TIFF_TAGS)
# 없어도 그림이 열리는 태그. 규격에 맞지 않으면 이 태그만 버린다. 나머지는 파일을 거부한다.
_TIFF_OPTIONAL = frozenset({282, 283, 296, 318, 319, 332, 334, 529, 532, 34675})
# 그림을 푸는 데 필요한 표식(SOF·DHT·SOS·DQT·DNL·DRI). 예약·확장 표식은 받지 않는다.
# 산술 부호화(0xC9~0xCF)는 브라우저가 표시하지 못하고, 조건 표(0xCC)에 다른 내용을 넣을 수 있어 받지 않는다.
_JPEG_PICTURE_MARKERS = frozenset({*range(0xC0, 0xC8), 0xDA, 0xDB, 0xDC, 0xDD})
# 안에 다시 EXIF 를 담을 수 있는 JPEG 계열 압축은 받지 않는다.
_TIFF_COMPRESSIONS = frozenset({1, 2, 3, 4, 5, 8, 32773, 32946, 34925, 50000})
_TIFF_DATA_TAGS = ((273, 279), (324, 325))
_TIFF_MAX_SAMPLES = 32
# 압축 방식과 그림 위치를 잘못 읽으면 검사를 지나치거나 그림이 빠진다.
_TIFF_CHECKED_TAGS = frozenset({254, 255, 258, 259, 262, 273, 277, 279, 324, 325})
# 한 줄마다 나눠 저장한 큰 그림도 넘지 않는 조각 수. 태그 하나와 파일 전체에 모두 적용한다. 개수를 부풀린 파일이 메모리를 쓰지 못하게 한다.
_MAX_PIECES = 200_000
# 버리는 하위 디렉터리: 축소본·EXIF·GPS·상호 운용 정보.
_TIFF_CHILD_DIRECTORIES = frozenset({330, 34665, 34853, 40965})
_TIFF_MAX_CHILD_DIRECTORIES = 100
# 애니메이션 PNG 의 모든 프레임을 푼 크기의 합. 확인하는 데 1~2초가 걸리는 양이다.
_PNG_MAX_PIXEL_BYTES = 4_000_000_000
_HEIC_BRANDS = frozenset(
    {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"hevm", b"hevs", b"mif1", b"mif2", b"msf1", b"miaf",
     b"MiHB", b"MiHA", b"MiHE", b"MiPr", b"tmap"}
)
# 화면에 보이는 그림과 그 구성·보조 그림(투명도·깊이·밝기). 나머지 항목은 비운다.
_HEIC_KEEP_ITEMS = frozenset({b"hvc1", b"grid", b"iden", b"iovl", b"tmap"})
# 다른 그림으로 만드는 항목이 다시 다른 항목을 재료로 쓰는 단계. 실제 사진은 두세 단계다.
_HEIC_MAX_DERIVATION = 8
_HEIC_KEEP_META = frozenset({b"hdlr", b"pitm", b"iinf", b"iloc", b"iref", b"iprp", b"idat", b"dinf", b"grpl"})
# 데이터가 이 파일 안에 있다는 표시. 다른 내용이면 외부 주소나 경로가 들어 있을 수 있다.
_HEIC_LOCAL_DATA = struct.pack(">I4sIII4sI", 28, b"dref", 0, 1, 12, b"url ", 1)
# 그림 사이의 관계. 항목 번호만 들어 있다. 나머지 종류는 비운다.
_HEIC_KEEP_REFERENCES = frozenset({b"dimg", b"thmb", b"cdsc", b"auxl", b"base", b"tbas", b"exbl", b"prem"})
_HEIC_KEEP_GROUPS = frozenset({b"altr", b"ster"})
_HEIC_KEEP_PROPERTIES = frozenset(
    {b"hvcC", b"ispe", b"colr", b"pixi", b"irot", b"imir", b"clap", b"pasp", b"auxC", b"rloc", b"lsel",
     b"clli", b"mdcv", b"amve"}
)
# 보조 그림의 종류(투명도·깊이·밝기·인물·피부 등). 자유롭게 적는 글자라 아는 것만 남긴다.
_HEIC_AUXILIARY_TYPES = frozenset(
    {b"urn:mpeg:hevc:2015:auxid:1", b"urn:mpeg:hevc:2015:auxid:2",
     b"urn:mpeg:mpegB:cicp:systems:auxiliary:alpha", b"urn:mpeg:mpegB:cicp:systems:auxiliary:depth",
     b"urn:com:apple:photo:2018:aux:portraiteffectsmatte", b"urn:com:apple:photo:2019:aux:semanticskinmatte",
     b"urn:com:apple:photo:2019:aux:semantichairmatte", b"urn:com:apple:photo:2019:aux:semanticteethmatte",
     b"urn:com:apple:photo:2020:aux:semanticglassesmatte", b"urn:com:apple:photo:2020:aux:semanticskymatte",
     b"urn:com:apple:photo:2020:aux:hdrgainmap"}
)
# 종류 뒤에 붙는 투명도 설명. 길이와 머리말이 정해져 있고 값은 4바이트다.
_HEIC_ALPHA_INFORMATION = bytes.fromhex("0000000c000000084e01a504")
_HEIC_MAX_BRANDS = 64
# 밝기 정보(tmap)의 가장 큰 크기. 색마다 값을 따로 적은 경우다.
_HEIC_MAX_TONE_MAP_BYTES = 142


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


def _colour_profile_size(head: bytes, limit: int) -> int:
    """색 프로필의 머리말(앞 40바이트)에 적힌 크기. 디코더가 쓰지 않는 잘못된 프로필이면 0."""
    size = int.from_bytes(head[:4], "big")
    return size if 128 <= size <= limit and head[36:40] == b"acsp" else 0


def _colour_profile(profile: bytes) -> bytes:
    """색 프로필에서 머리말에 적힌 크기까지만 남긴다."""
    return profile[:_colour_profile_size(profile[:40], len(profile))]


def _jpeg_colour_profile(parts: list[bytes]) -> bytes:
    """순서 번호와 개수가 앞에 붙어 나뉜 색 프로필을 이어 붙여 정리한 뒤 다시 나눈다."""
    parts = sorted(parts, key=lambda part: part[:1])
    if len(parts) > 255 or any(part[:2] != bytes((number, len(parts))) for number, part in enumerate(parts, 1)):
        return b""
    profile = _colour_profile(b"".join(part[2:] for part in parts))
    pieces = [profile[start:start + 65519] for start in range(0, len(profile), 65519)]
    return b"".join(
        b"\xff\xe2" + struct.pack(">H", len(piece) + 16) + b"ICC_PROFILE\x00" + bytes((number, len(pieces))) + piece
        for number, piece in enumerate(pieces, 1)
    )


def _strip_jpeg(data: bytes, orientation: int) -> bytes:
    if data[:2] != b"\xff\xd8":
        raise InvalidImageError("Invalid JPEG header")
    exif = b""
    if orientation != 1:
        payload = b"Exif\x00\x00" + _orientation_tiff(orientation)
        exif = b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    # 머리말은 하나씩만 쓰인다. 되풀이되면 JFIF 는 처음 것, Adobe 는 디코더처럼 마지막 것만 남긴다.
    header = adobe = b""
    body: list[bytes] = []
    profile: list[bytes] = []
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
        if len(body) + len(profile) > _MAX_PIECES:
            raise InvalidImageError("Too many JPEG segments")
        payload = data[position + 2:end]
        segment = bytes((0xFF, marker)) + data[position:end]
        position = end
        if marker == 0xE0:
            # JFIF 머리말은 앞 14바이트만 필요하다. 뒤에는 미리보기 사진이 들어갈 수 있다.
            if not header and payload.startswith(b"JFIF\x00") and len(payload) >= 14:
                jfif = payload[:12] + b"\x00\x00"
                header = b"\xff\xe0" + struct.pack(">H", len(jfif) + 2) + jfif
        elif marker == 0xE2 and payload.startswith(b"ICC_PROFILE\x00"):
            profile.append(payload[12:])
        elif marker == 0xEE and payload.startswith(b"Adobe") and len(payload) >= 12:
            # 색 변환 값은 앞 12바이트에 있다. 뒤에 붙은 것은 버린다.
            adobe = b"\xff\xee" + struct.pack(">H", 14) + payload[:12]
        elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
            continue
        elif marker in _JPEG_PICTURE_MARKERS:
            if _jpeg_table_end(marker, payload) != len(payload):
                raise InvalidImageError("Invalid JPEG segment size")
            body.append(segment)
        else:
            raise InvalidImageError("Unsupported JPEG marker")
        if marker == 0xDA:
            has_scan = True
            end = _jpeg_scan_end(data, position)
            body.append(data[position:end])
            position = end
    return b"".join((b"\xff\xd8", header, exif, adobe, _jpeg_colour_profile(profile), *body, b"\xff\xd9"))


def _jpeg_table_end(marker: int, payload: bytes) -> int:
    """표나 머리말의 내용이 실제로 끝나는 위치. 뒤에 다른 내용이 붙었는지 확인하는 데 쓴다."""
    if marker in {0xDC, 0xDD}:
        return 2
    if marker == 0xDA:
        return 4 + 2 * payload[0]
    if 0xC0 <= marker <= 0xC7 and marker != 0xC4:
        return 6 + 3 * payload[5]
    position = 0
    while position < len(payload):
        if marker == 0xDB:
            position += 129 if payload[position] >> 4 else 65
        else:
            position += 17 + sum(payload[position + 1:position + 17])
    return position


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


def _png_chunk(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))


def _png_size_limit(kind: bytes, header: bytes, colours: int) -> int | None:
    """색상 유형과 팔레트 색 수(colours)에 따라 크기가 정해지는 청크의 최대 크기."""
    colour = header[9]
    if kind == b"PLTE":
        return 3 * (1 << min(header[8], 8))
    if kind == b"hIST":
        return 2 * colours
    if kind == b"sBIT":
        return 3 if colour == 3 else _PNG_CHANNELS.get(colour, 0)
    if kind == b"bKGD":
        return {2: 6, 3: 1, 6: 6}.get(colour, 2)
    if kind == b"tRNS":
        return {0: 2, 2: 6, 3: colours}.get(colour, 0)
    return None


def _png_colour_profile(payload: bytes) -> bytes:
    """색 프로필은 압축된 그대로 두고, 자유롭게 적는 이름과 압축 데이터 뒤에 붙은 내용을 뺀다."""
    _, _, compressed = payload.partition(b"\x00")
    reader = zlib.decompressobj()
    try:
        original = reader.decompress(compressed[1:], _PNG_MAX_PROFILE_BYTES)
    except zlib.error:
        return b""
    profile = _colour_profile(original)
    if compressed[:1] != b"\x00" or not reader.eof or not profile:
        # 끝까지 풀리지 않는 프로필은 색에 쓰이지 않고 다른 내용일 수 있어 버린다.
        return b""
    compressed = compressed[1:len(compressed) - len(reader.unused_data)]
    if profile != original:
        compressed = zlib.compress(profile)
    return _png_chunk(b"iCCP", b"ICC Profile\x00\x00" + compressed)


def _png_pixel_bytes(header: bytes, width: int, height: int) -> int:
    """압축을 푼 그림 데이터의 크기. 줄마다 앞에 1바이트가 더 있다."""
    bits = header[8] * _PNG_CHANNELS.get(header[9], 0)
    total = 0
    for left, top, across, down in _PNG_PASSES if header[12] else ((0, 0, 1, 1),):
        columns, rows = (width - left + across - 1) // across, (height - top + down - 1) // down
        if columns > 0 and rows > 0:
            total += rows * (1 + (columns * bits + 7) // 8)
    return total


def _check_png_pixels(pieces: list[bytes], limit: int) -> None:
    """그림 데이터의 압축이 끝난 뒤나 그림 크기를 넘는 자리에 다른 내용이 있으면 거부한다."""
    reader = zlib.decompressobj()
    total = 0
    # 읽지 않은 입력은 매번 복사되므로 입력도 나눠 넣는다.
    parts = (piece[start:start + 65536] for piece in pieces for start in range(0, len(piece), 65536))
    for part in parts:
        while part:
            try:
                total += len(reader.decompress(part, 65536))
            except zlib.error as exc:
                raise InvalidImageError("Invalid PNG image data") from exc
            if reader.unused_data or total > limit:
                raise InvalidImageError("Unexpected data after PNG image")
            part = reader.unconsumed_tail


def _strip_png(data: bytes, orientation: int) -> bytes:
    if data[:8] != _PNG_SIGNATURE:
        raise InvalidImageError("Invalid PNG header")
    if data[12:16] != b"IHDR":
        raise InvalidImageError("Missing PNG header chunk")
    header = data[16:29]
    # 첫 그림과, 애니메이션이면 fcTL 마다 시작하는 프레임. 크기와 압축 데이터 조각을 모은다.
    pictures: list[tuple[int, int, list[bytes]]] = [(*struct.unpack_from(">II", header), [])]
    colours = 0
    seen: set[bytes] = set()
    output = [_PNG_SIGNATURE]
    count = 0
    position = 8
    while True:
        count += 1
        length = struct.unpack_from(">I", data, position)[0]
        end = position + 12 + length
        kind = data[position + 4:position + 8]
        if end > len(data):
            raise InvalidImageError("Truncated PNG chunk")
        if count > _MAX_PIECES:
            raise InvalidImageError("Too many PNG chunks")
        if length != _PNG_SIZES.get(kind, length):
            raise InvalidImageError("Invalid PNG chunk size")
        limit = _png_size_limit(kind, header, colours)
        if limit is not None and length > limit:
            raise InvalidImageError("Invalid PNG chunk size")
        if kind == b"PLTE":
            colours = length // 3
        if kind not in {b"IDAT", b"fcTL", b"fdAT"} and (kind in _PNG_KEEP or kind == b"iCCP"):
            if kind in seen:
                # 디코더는 하나만 쓰므로 나머지에 다른 내용을 넣을 수 있다.
                raise InvalidImageError("Repeated PNG chunk")
            seen.add(kind)
        if kind in _PNG_KEEP:
            output.append(data[position:end])
        elif kind == b"iCCP":
            output.append(_png_colour_profile(data[position + 8:end - 4]))
        elif not kind[0] & 0x20:
            raise InvalidImageError("Unsupported PNG chunk")
        if kind == b"fcTL":
            width, height, left, top = struct.unpack_from(">4I", data, position + 12)
            if left + width > pictures[0][0] or top + height > pictures[0][1]:
                # 프레임을 크게 적으면 아래의 크기 확인이 소용없어진다.
                raise InvalidImageError("PNG frame is outside the image")
            pictures.append((width, height, []))
        elif kind in {b"IDAT", b"fdAT"}:
            # fdAT 는 앞 4바이트가 순서 번호다.
            pictures[-1][2].append(data[position + (8 if kind == b"IDAT" else 12):end - 4])
        if kind == b"IHDR" and orientation != 1:
            output.append(_png_chunk(b"eXIf", _orientation_tiff(orientation)))
        if kind == b"IEND":
            limits = [_png_pixel_bytes(header, width, height) if pieces else 0 for width, height, pieces in pictures]
            if sum(limits) > _PNG_MAX_PIXEL_BYTES:
                raise InvalidImageError("PNG animation is too large")
            for (_, _, pieces), limit in zip(pictures, limits):
                _check_png_pixels(pieces, limit)
            return b"".join(output)
        position = end


def _riff_chunks(data: bytes, position: int, limit: int):
    count = 0
    while position < limit:
        count += 1
        if count > _MAX_PIECES:
            raise InvalidImageError("Too many WebP chunks")
        size = struct.unpack_from("<I", data, position + 4)[0]
        end = position + 8 + size
        if end > limit:
            raise InvalidImageError("Truncated WebP chunk")
        yield data[position:position + 4], data[position + 8:end]
        position = end + (size & 1)


def _reject_repeated_webp(kinds: list[bytes]) -> None:
    kinds = [kind for kind in kinds if kind in _WEBP_KEEP and kind != b"ANMF"]
    if len(kinds) != len(set(kinds)):
        # 디코더는 하나만 쓰므로 나머지에 다른 내용을 넣을 수 있다.
        raise InvalidImageError("Repeated WebP chunk")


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
    _reject_repeated_webp([kind for kind, _ in _riff_chunks(data, 12, limit)])
    profile = _colour_profile(dict(_riff_chunks(data, 12, limit)).get(b"ICCP", b""))
    for kind, payload in _riff_chunks(data, 12, limit):
        if kind not in _WEBP_KEEP:
            continue
        if len(payload) != _WEBP_SIZES.get(kind, len(payload)):
            raise InvalidImageError("Invalid WebP chunk size")
        if kind == b"VP8X":
            extended = True
            flags = payload[0] & ~(_WEBP_EXIF_FLAG | _WEBP_XMP_FLAG)
            if orientation != 1:
                flags |= _WEBP_EXIF_FLAG
            if not profile:
                flags &= ~_WEBP_ICC_FLAG
            payload = bytes((flags,)) + payload[1:]
        elif kind == b"ICCP":
            if not profile:
                continue
            payload = profile
        elif kind == b"ANMF":
            # 애니메이션 프레임은 앞 16바이트가 위치·시간이고 뒤에 다시 청크가 이어진다.
            _reject_repeated_webp([inner for inner, _ in _riff_chunks(payload, 16, len(payload))])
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


def _gif_extension(block: bytes) -> bytes:
    """장면 전환·반복 횟수·색 프로필만 다시 만든다. 그 밖의 확장과 뒤에 붙은 하위 블록은 버린다."""
    label, size, payload = block[1], block[2], block[3:]
    if label == 0xF9 and size >= 4:
        return b"\x21\xf9\x04" + payload[:4] + b"\x00"
    if label != 0xFF or size != 11:
        return b""
    name, position = payload[:11], 11
    if name == _GIF_COLOUR_PROFILE:
        original = bytearray()
        while payload[position]:
            original += payload[position + 1:position + 1 + payload[position]]
            position += payload[position] + 1
        profile = _colour_profile(bytes(original))
        pieces = [profile[start:start + 255] for start in range(0, len(profile), 255)]
        blocks = b"".join(bytes((len(piece),)) + piece for piece in pieces)
        return b"\x21\xff\x0b" + name + blocks + b"\x00" if profile else b""
    if name in _GIF_LOOP_APPLICATIONS:
        while payload[position]:
            if payload[position] >= 3 and payload[position + 1] == 1:
                return b"\x21\xff\x0b" + name + b"\x03" + payload[position + 1:position + 4] + b"\x00"
            position += payload[position] + 1
    return b""


def _strip_gif(data: bytes, _orientation: int) -> bytes:
    if data[:6] not in {b"GIF87a", b"GIF89a"}:
        raise InvalidImageError("Invalid GIF header")
    position = 13 + (3 << ((data[10] & 7) + 1) if data[10] & 0x80 else 0)
    output = [data[:position]]
    has_image = False
    while True:
        if has_image and position == len(data):
            # 종료 표시만 빠진 파일은 디코더가 읽으므로 받는다.
            return b"".join((*output, b"\x3b"))
        start = position
        kind = data[position]
        if kind == 0x3B:
            return b"".join((*output, b"\x3b"))
        if kind == 0x2C:
            flags = data[position + 9]
            position += 10 + (3 << ((flags & 7) + 1) if flags & 0x80 else 0)
            position = _gif_subblocks_end(data, position + 1)
            has_image = True
        elif kind == 0x21:
            position = _gif_subblocks_end(data, position + 2)
        else:
            raise InvalidImageError("Invalid GIF block")
        if position > len(data):
            raise InvalidImageError("Truncated GIF block")
        if len(output) > _MAX_PIECES:
            raise InvalidImageError("Too many GIF blocks")
        block = data[start:position]
        output.append(block if kind == 0x2C else _gif_extension(block))


def _tiff_private_ranges(
    data: bytes, order: str, offsets: list[int]
) -> tuple[list[tuple[int, int]], list[tuple[int, int]]]:
    """디렉터리 표와 버리는 태그의 값이 놓인 구간, 그리고 축소본(330)의 그림 태그 값이 놓인 구간.

    축소본은 본 그림과 색 정보 값을 함께 쓰기도 해서 따로 돌려준다. 남기는 태그의 값과는 겹쳐도 되지만
    그림 데이터와는 겹치면 안 된다. 페이지의 그림 태그 가운데 규격에 맞지 않아 버린 것은 호출하는 쪽이 모은다.
    """
    ranges: list[tuple[int, int]] = []
    shared: list[tuple[int, int]] = []
    pages = set(offsets)
    pictures = set(offsets)
    dimensions: dict[int, dict[int, int]] = {}
    child_pictures: dict[int, set[int]] = {}
    waiting, seen = list(offsets), set(offsets)
    # 겹쳐 놓은 디렉터리를 거듭 훑지 않는다. 깨진 하위 디렉터리의 개수는 믿을 수 없어 조금 넉넉히 둔다.
    remaining = len(data) + _MAX_PIECES * 12
    listed = 0

    def visit(parent: int, children: set[int], is_picture: bool) -> None:
        if any((child in pictures) != is_picture for child in (children & seen) - pages):
            # 그림인지가 훑는 순서에 따라 달라져 크기를 비교하지 못한다.
            raise InvalidImageError("TIFF directory is used in two ways")
        if is_picture:
            child_pictures.setdefault(parent, set()).update(children)
        children = children - seen
        seen.update(children)
        if is_picture:
            pictures.update(children)
        waiting.extend(children)
        if len(seen) > len(offsets) + _TIFF_MAX_CHILD_DIRECTORIES:
            raise InvalidImageError("Too many TIFF directories")

    while waiting:
        offset = waiting.pop()
        if offset + 2 > len(data):
            continue
        end = min(offset + 2 + struct.unpack_from(order + "H", data, offset)[0] * 12, len(data))
        ranges.append((offset, end))
        remaining -= end - offset
        if remaining < 0:
            raise InvalidImageError("Overlapping TIFF directories")
        for start in range(offset + 2, end - 11, 12):
            tag, kind, amount = struct.unpack_from(order + "HHI", data, start)
            size = _TIFF_TYPE_SIZES.get(kind, 0) * amount
            value = start + 8 if size <= 4 else struct.unpack_from(order + "I", data, start + 8)[0]
            if offset in pictures and tag in {256, 257} and kind in {3, 4}:
                number = struct.unpack_from(order + ("H" if kind == 3 else "I"), data, start + 8)[0]
                dimensions.setdefault(offset, {})[tag] = number
            if size > 4 and not (offset in pages and tag in _TIFF_KEEP):
                (shared if offset in pictures and tag in _TIFF_KEEP else ranges).append((value, value + size))
                if len(ranges) + len(shared) > _MAX_PIECES:
                    raise InvalidImageError("Too many TIFF tags")
            if tag in _TIFF_CHILD_DIRECTORIES and kind in {4, 13} and value + size <= len(data):
                listed += amount
                if amount > _TIFF_MAX_CHILD_DIRECTORIES or listed > _MAX_PIECES:
                    raise InvalidImageError("Too many TIFF directories")
                children = set(struct.unpack_from(f"{order}{amount}I", data, value))
                visit(offset, children, tag == 330 and offset in pictures)
        if offset not in pages and end + 4 <= len(data):
            # 하위 디렉터리도 페이지처럼 다음 디렉터리로 이어질 수 있다.
            following = struct.unpack_from(order + "I", data, end)[0]
            if following:
                visit(offset, {following}, offset in pictures)
    pixels = {offset: size.get(256, 0) * size.get(257, 0) for offset, size in dimensions.items()}
    # 작은 페이지부터 따라가면, 여러 페이지가 함께 가리키는 하위 그림은 가장 작은 페이지와 비교된다.
    visited = set(offsets)
    for page in sorted(offsets, key=lambda offset: pixels.get(offset, 0)):
        waiting = [page]
        while waiting:
            children = child_pictures.get(waiting.pop(), set()) - visited
            visited |= children
            waiting.extend(children)
            if any(pixels.get(child, 0) > pixels.get(page, 0) for child in children):
                # 축소본 표시가 없어도, 버리는 쪽이 그 페이지의 그림보다 크면 그쪽이 본 그림이다.
                raise InvalidImageError("TIFF picture is stored in a child directory")
    return ranges, shared


def _copy_ranges(data: bytes, output: bytearray, ranges: list[tuple[int, int]]) -> None:
    """여러 조각이 같은 구간을 가리켜도 한 번씩만 복사한다."""
    copied = 0
    for start, end in sorted(ranges):
        start = max(start, copied)
        if start < end:
            output[start:end] = data[start:end]
            copied = end


def _ranges_overlap(first: list[tuple[int, int]], second: list[tuple[int, int]]) -> bool:
    first, second = sorted(first), sorted(second)
    left = right = 0
    while left < len(first) and right < len(second):
        if max(first[left][0], second[right][0]) < min(first[left][1], second[right][1]):
            return True
        if first[left][1] <= second[right][1]:
            left += 1
        else:
            right += 1
    return False


def _strip_tiff(data: bytes, _orientation: int) -> bytes:
    """빈 파일에 남길 태그와 그림 데이터만 같은 위치로 옮긴다. 가리키는 곳이 없던 자투리도 남지 않는다."""
    order = {b"II": "<", b"MM": ">"}.get(data[:2])
    if order is None or struct.unpack_from(order + "H", data, 2)[0] != 42:
        raise InvalidImageError("Unsupported TIFF header")
    output = bytearray(len(data))
    output[:8] = data[:8]

    values: list[tuple[int, int]] = []
    pieces: list[tuple[int, int]] = []
    dropped: list[tuple[int, int]] = []

    def drop(start: int, size: int) -> None:
        # 그림 데이터가 이 자리를 덮으면 버린 값이 다시 복사된다.
        dropped.append((start, start + size))
        if len(dropped) > _MAX_PIECES:
            raise InvalidImageError("Too many TIFF tags")

    def keep(kept: list[tuple[int, int]], start: int, size: int) -> None:
        # 크기를 파일 끝까지 부풀리면 그림 뒤의 정보가 그림 데이터로 남는다.
        if start + size > len(data):
            raise InvalidImageError("Invalid TIFF data range")
        kept.append((start, start + size))
        if len(values) + len(pieces) > _MAX_PIECES:
            raise InvalidImageError("Too many TIFF image pieces")

    seen: set[int] = set()
    directory_bytes = 0
    offset = struct.unpack_from(order + "I", data, 4)[0]
    while offset:
        if offset in seen:
            raise InvalidImageError("Repeated TIFF directory")
        seen.add(offset)
        count = struct.unpack_from(order + "H", data, offset)[0]
        end = offset + 2 + count * 12
        directory_bytes += end + 4 - offset
        if directory_bytes > len(data):
            raise InvalidImageError("Overlapping TIFF directories")
        following = struct.unpack_from(order + "I", data, end)[0]
        found: dict[int, tuple[int, int, int, int]] = {}
        numbers: dict[int, tuple[int, ...]] = {}
        has_child_pictures = False
        for start in range(offset + 2, end, 12):
            tag, kind, amount = struct.unpack_from(order + "HHI", data, start)
            has_child_pictures |= tag == 330
            if tag not in _TIFF_KEEP or amount == 0:
                continue
            if tag in found:
                raise InvalidImageError("Repeated TIFF tag")
            size = _TIFF_TYPE_SIZES.get(kind, 0) * amount
            value = start + 8 if size <= 4 else struct.unpack_from(order + "I", data, start + 8)[0]
            kinds, limit = _TIFF_TAGS[tag]
            if tag in {258, 338, 339}:
                limit = _TIFF_MAX_SAMPLES
            if kind not in kinds or 0 < limit < amount:
                if tag in _TIFF_OPTIONAL:
                    if size > 4:
                        drop(value, size)
                    continue
                raise InvalidImageError("Invalid TIFF image tag")
            if tag == 34675:
                whole, size = size, _colour_profile_size(data[value:value + 40], min(size, len(data) - value))
                if whole > max(size, 4):
                    # 머리말에 적힌 크기 뒤에 붙은 내용과, 디코더가 쓰지 않는 프로필.
                    drop(value + size, whole - size)
                if not size:
                    continue
            if tag in _TIFF_CHECKED_TAGS:
                numbers[tag] = struct.unpack_from(f"{order}{amount}{'H' if kind == 3 else 'I'}", data, value)
            found[tag] = (start, amount, value, size)
        samples, bits = numbers.get(277, (1,))[0], numbers.get(258, (1,))[0]
        if any(found[tag][1] > samples for tag in (258, 338, 339) if tag in found):
            raise InvalidImageError("Invalid TIFF sample count")
        if 320 in found:
            if numbers.get(262) != (3,):
                # 색상표를 쓰지 않는 그림에 붙은 표에는 다른 내용을 넣을 수 있다.
                _, _, value, size = found.pop(320)
                if size > 4:
                    drop(value, size)
            elif bits > 16 or found[320][1] != 3 << bits:
                raise InvalidImageError("Invalid TIFF colour map")
        entries: list[bytes] = []
        for start, _, value, size in found.values():
            entry = data[start:start + 12]
            if size > 4:
                keep(values, value, size)
            else:
                # 값이 4바이트보다 짧으면 남는 자리도 비운다.
                entry = entry[:8 + size].ljust(12, b"\x00")
            entries.append(entry)
        if has_child_pictures and (numbers.get(254, (0,))[0] & 1 or numbers.get(255) == (2,)):
            # DNG 처럼 여기에는 축소본만 있고 본 그림은 버리는 하위 디렉터리에 있다.
            raise InvalidImageError("TIFF picture is stored in a child directory")
        if numbers.get(259, (1,))[0] not in _TIFF_COMPRESSIONS:
            raise InvalidImageError("Unsupported TIFF compression")
        if not any(numbers.get(offsets_tag) for offsets_tag, _ in _TIFF_DATA_TAGS):
            raise InvalidImageError("Missing TIFF image data")
        for offsets_tag, sizes_tag in _TIFF_DATA_TAGS:
            offsets, sizes = numbers.get(offsets_tag, ()), numbers.get(sizes_tag, ())
            if len(offsets) != len(sizes):
                raise InvalidImageError("Invalid TIFF image data table")
            for start, size in zip(offsets, sizes):
                keep(pieces, start, size)
        directory = struct.pack(order + "H", len(entries)) + b"".join(entries) + struct.pack(order + "I", following)
        output[offset:end + 4] = directory.ljust(end + 4 - offset, b"\x00")
        offset = following
    private, shared = _tiff_private_ranges(data, order, sorted(seen))
    if _ranges_overlap(values + pieces, dropped + private) or _ranges_overlap(pieces, shared):
        raise InvalidImageError("TIFF picture overlaps private data")
    _copy_ranges(data, output, values + pieces)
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
    """빈 파일에 그림 항목만 같은 위치로 옮긴다. 회전은 그림 속성(irot)이라 그대로 남는다."""
    output = bytearray(len(data))
    meta: tuple[int, int] | None = None
    has_type = False
    pictures: list[tuple[int, int]] = []
    for kind, start, body, end in _iso_boxes(data, 0, len(data)):
        output[start:body] = data[start:body]
        if kind == b"ftyp" and not has_type:
            has_type = True
            output[body:end] = _heic_file_type(data[body:end])
        elif kind == b"meta" and meta is None:
            meta = (body, end)
        elif kind == b"mdat":
            pictures.append((body, end))
            if len(pictures) > _MAX_PIECES:
                raise InvalidImageError("Too many HEIC data boxes")
        elif kind in {b"ftyp", b"meta", b"moov", b"moof"}:
            # 되풀이된 상자에는 다른 내용을 넣을 수 있다. 연속 촬영·동영상은 비우면 재생되지 않으므로 받지 않는다.
            raise InvalidImageError("Unsupported HEIC structure")
        else:
            # 제조사 전용 상자는 같은 크기의 빈 상자로 바꾼다.
            output[start + 4:start + 8] = b"free"
    if meta is None:
        raise InvalidImageError("Missing HEIC metadata box")
    _copy_heic_meta(data, output, *meta, pictures)
    return bytes(output)


def _heic_file_type(payload: bytes) -> bytes:
    """형식 표시에서 아는 브랜드만 남긴다. 버전은 비우고, 모르는 브랜드는 대표 브랜드로 바꾼다."""
    major = payload[:4]
    if not 8 <= len(payload) <= 8 + _HEIC_MAX_BRANDS * 4 or len(payload) % 4 or major not in _HEIC_BRANDS:
        raise InvalidImageError("Unsupported HEIC file type")
    brands = (payload[start:start + 4] for start in range(8, len(payload), 4))
    return major + bytes(4) + b"".join(brand if brand in _HEIC_BRANDS else major for brand in brands)


def _copy_heic_boxes(data: bytes, output: bytearray, start: int, limit: int, keep: frozenset[bytes]) -> dict:
    """keep 에 든 상자만 옮기고 나머지는 같은 크기의 빈 상자(free)로 바꾼다. 순서와 번호는 유지된다."""
    boxes: dict[bytes, tuple[int, int]] = {}
    for kind, box, body, end in _iso_boxes(data, start, limit):
        output[box:body] = data[box:body]
        if kind in keep:
            output[body:end] = data[body:end]
            boxes[kind] = (body, end)
        else:
            output[box + 4:box + 8] = b"free"
            output[body:end] = bytes(end - body)
    return boxes


def _copy_heic_links(
    data: bytes, output: bytearray, name: bytes, body: int, limit: int, keep: frozenset[bytes]
) -> None:
    """항목 참조(iref)와 묶음(grpl)에서 아는 상자만 앞으로 모으고, 남은 자리는 표 뒤의 빈 상자로 만든다.

    참조 표 안에 빈 상자를 두면 디코더가 그것도 참조로 읽으므로 표 밖으로 뺀다.
    """
    # 참조는 번호와 개수(2바이트), 묶음은 버전·묶음 번호·개수(12바이트) 뒤에 항목 번호가 이어진다.
    if name == b"iref":
        start, size = body + 4, 2 if data[body] == 0 else 4
        head, count_size = size, 2
    else:
        start, size, head, count_size = body, 4, 8, 4
    links = bytearray()
    for kind, _, first, last in _iso_boxes(data, start, limit):
        if kind not in keep:
            continue
        numbers = first + head + count_size
        if last != numbers + int.from_bytes(data[first + head:numbers], "big") * size:
            raise InvalidImageError("Invalid HEIC item reference")
        links += struct.pack(">I4s", last - first + 8, kind) + data[first:last]
    # 상자 머리말의 크기 칸은 4바이트이거나, 종류 뒤에 8바이트가 더 있다.
    header = body - (8 if data[body - 4:body] == name else 16)
    table = b""
    if links:
        table = struct.pack(">I4s", 8 + start - body + len(links), name) + data[body:start] + links
    # 빼는 상자는 모두 8바이트 이상이라, 남은 자리에도 빈 상자의 머리말이 들어간다.
    space = limit - header - len(table)
    output[header:limit] = table + (struct.pack(">I4s", space, b"free") + bytes(space - 8) if space else b"")


def _copy_heic_meta(
    data: bytes, output: bytearray, start: int, limit: int, pictures: list[tuple[int, int]]
) -> None:
    output[start:start + 4] = data[start:start + 4]
    seen: set[bytes] = set()
    for kind, *_ in _iso_boxes(data, start + 4, limit):
        if kind in seen:
            # 아래에서 비우는 이름과 데이터는 종류마다 하나만 다룬다.
            raise InvalidImageError("Repeated HEIC metadata box")
        if kind in _HEIC_KEEP_META:
            seen.add(kind)
    boxes = _copy_heic_boxes(data, output, start + 4, limit, _HEIC_KEEP_META)
    if not {b"pitm", b"iinf", b"iloc", b"iprp"} <= boxes.keys():
        raise InvalidImageError("Missing HEIC item tables")
    if b"dinf" in boxes and data[slice(*boxes[b"dinf"])] != _HEIC_LOCAL_DATA:
        raise InvalidImageError("Unsupported HEIC data reference")
    if b"hdlr" in boxes:
        # 처리기 종류 뒤는 예약 칸과, 만든 프로그램이 자유롭게 적는 이름이다.
        body, end = boxes[b"hdlr"]
        output[body + 12:end] = bytes(max(end - body - 12, 0))
    for kind, _, body, end in _iso_boxes(data, *boxes[b"iprp"]):
        if kind == b"ipco":
            _copy_heic_boxes(data, output, body, end, _HEIC_KEEP_PROPERTIES)
            for name, box, first, last in _iso_boxes(data, body, end):
                if last - first != _heic_property_size(name, data[first:last]):
                    raise InvalidImageError("Invalid HEIC property size")
                if name == b"hvcC":
                    output[first:last] = _heic_decoder_settings(data[first:last])
                if name == b"auxC":
                    output[first:last] = _heic_auxiliary_type(data[first:last])
                if name == b"colr" and data[first:first + 4] != b"nclx":
                    known = data[first:first + 4] in {b"prof", b"rICC"}
                    profile = _colour_profile(data[first + 4:last]) if known else b""
                    if profile:
                        output[first + 4:last] = profile.ljust(last - first - 4, b"\x00")
                    else:
                        # 모르는 종류와 잘못된 프로필. 속성은 순서로 가리키므로 자리는 빈 상자로 남긴다.
                        output[first:last] = bytes(last - first)
                        output[box + 4:box + 8] = b"free"
        elif kind != b"ipma":
            raise InvalidImageError("Unsupported HEIC property box")
        elif _heic_associations_end(data, body, end) != end:
            raise InvalidImageError("Invalid HEIC property table")
    if b"iref" in boxes:
        _copy_heic_links(data, output, b"iref", *boxes[b"iref"], _HEIC_KEEP_REFERENCES)
    if b"grpl" in boxes:
        _copy_heic_links(data, output, b"grpl", *boxes[b"grpl"], _HEIC_KEEP_GROUPS)
    if b"idat" in boxes:
        body, end = boxes[b"idat"]
        output[body:end] = bytes(end - body)
        pictures = sorted([*pictures, (body, end)])

    body, end = boxes[b"iinf"]
    items: set[int] = set()
    visible: set[int] = set()
    ready: set[int] = set()
    coded: set[int] = set()
    # 다른 그림으로 만드는 항목의 종류와, 데이터의 앞 2바이트와 크기.
    derived: dict[int, tuple[bytes, bytes, int]] = {}
    for kind, _, entry, entry_end in _iso_boxes(data, body + (6 if data[body] == 0 else 8), end):
        if kind != b"infe" or data[entry] not in {2, 3}:
            raise InvalidImageError("Unsupported HEIC item entry")
        wide = data[entry] == 3
        item_id = struct.unpack_from(">I" if wide else ">H", data, entry + 4)[0]
        named = entry + (14 if wide else 12)
        if item_id in items:
            # 같은 번호의 EXIF 항목까지 그림으로 보고 남기게 된다.
            raise InvalidImageError("Repeated HEIC item")
        items.add(item_id)
        if len(items) > _MAX_PIECES:
            raise InvalidImageError("Too many HEIC items")
        if data[named - 4:named] in _HEIC_KEEP_ITEMS:
            visible.add(item_id)
            if data[named - 4:named] == b"hvc1":
                coded.add(item_id)
            else:
                derived[item_id] = (data[named - 4:named], b"", 0)
                if data[named - 4:named] == b"iden":
                    # 다른 그림을 그대로 가리키는 항목은 데이터가 없다. 가리키는 그림은 아래에서 확인한다.
                    ready.add(item_id)
        # 항목 이름도 자유롭게 적는 글자다.
        output[named:entry_end] = bytes(max(entry_end - named, 0))
    kept: list[tuple[int, int]] = []
    private: list[tuple[int, int]] = []
    for item_id, first, last in _heic_extents(data, boxes):
        (kept if item_id in visible else private).append((first, last))
        if len(kept) + len(private) > _MAX_PIECES:
            raise InvalidImageError("Too many HEIC item ranges")
        if item_id in visible:
            # 비운 상자나 표 안을 가리키면 지운 내용이 다시 복사된다.
            # 상자는 서로 겹치지 않으므로 바로 앞에서 시작하는 상자 하나만 보면 된다.
            index = bisect_right(pictures, (first, len(data))) - 1
            if index < 0 or last > pictures[index][1]:
                raise InvalidImageError("HEIC picture is outside the image data")
            ready.add(item_id)
            if item_id in derived:
                kind, head, size = derived[item_id]
                derived[item_id] = (kind, (head + data[first:min(last, first + 2)])[:2], size + last - first)
    body, end = boxes[b"pitm"]
    if end - body != (6 if data[body] == 0 else 8):
        raise InvalidImageError("Invalid HEIC primary item")
    primary = struct.unpack_from(">H" if data[body] == 0 else ">I", data, body + 4)[0]
    sources = _heic_source_items(data, *boxes[b"iref"], visible) if b"iref" in boxes else {}
    # 실제 그림 데이터까지 이어지는 항목만 쓸 수 있다. 재료가 없거나 서로를 가리키면 보여 줄 그림이 없다.
    usable = coded & ready
    for _ in range(_HEIC_MAX_DERIVATION):
        usable |= {item_id for item_id, items in sources.items() if item_id in ready and items and usable.issuperset(items)}
    if not {primary}.union(*sources.values()) <= usable:
        # 대표 그림이나 이어 붙일 조각을 모르는 종류라 비웠으면 보이지 않는 사진이 저장된다.
        raise InvalidImageError("Missing HEIC picture data")
    for item_id, (kind, head, size) in derived.items():
        if item_id in ready:
            _check_heic_derived_size(kind, head, size, len(sources.get(item_id, ())))
    if _ranges_overlap(kept, private):
        raise InvalidImageError("HEIC picture overlaps private data")
    _copy_ranges(data, output, kept)


def _heic_decoder_settings(payload: bytes) -> bytes:
    """해독에 필요한 설정(VPS·SPS·PPS)만 앞으로 모은다. 자유롭게 적는 부가 메시지(SEI) 등은 버린다."""
    kept: list[bytes] = []
    position = 23
    for _ in range(payload[22]):
        start = position
        count = struct.unpack_from(">H", payload, position + 1)[0]
        position += 3
        for _ in range(count):
            position += 2 + struct.unpack_from(">H", payload, position)[0]
        if payload[start] & 0x3F in {32, 33, 34}:
            kept.append(payload[start:position])
    return (payload[:22] + bytes((len(kept),)) + b"".join(kept)).ljust(len(payload), b"\x00")


def _heic_auxiliary_type(payload: bytes) -> bytes:
    """보조 그림의 종류. 속성이 없으면 열지 못하는 디코더가 있어, 모르는 종류는 같은 크기로 비워 둔다."""
    name, _, extra = payload[4:].partition(b"\x00")
    kept = b""
    if name in _HEIC_AUXILIARY_TYPES:
        kept = name + b"\x00"
        if extra.startswith(_HEIC_ALPHA_INFORMATION):
            kept += extra[:len(_HEIC_ALPHA_INFORMATION) + 4]
    return (bytes(4) + kept).ljust(len(payload), b"\x00")[:len(payload)]


def _check_heic_derived_size(kind: bytes, head: bytes, size: int, sources: int) -> None:
    """그림을 이어 붙이거나 겹치는 방법을 적은 항목 뒤에 다른 내용이 붙었는지 확인한다."""
    # 두 번째 바이트의 마지막 비트가 켜지면 크기와 위치를 4바이트씩 적는다.
    number = 4 if head[1:2] and head[1] & 1 else 2
    if kind == b"grid":
        valid = size == 4 + number * 2
    elif kind == b"iovl":
        valid = size == 10 + number * 2 * (1 + sources)
    else:
        valid = size <= (_HEIC_MAX_TONE_MAP_BYTES if kind == b"tmap" else 0)
    if not valid:
        raise InvalidImageError("Invalid HEIC derived item size")


def _heic_property_size(name: bytes, payload: bytes) -> int:
    """속성의 내용이 실제로 차지하는 크기. 정해진 크기가 없으면 상자 크기를 그대로 쓴다."""
    if name == b"pixi":
        if payload[4] > 4:
            raise InvalidImageError("Invalid HEIC channel count")
        return 5 + payload[4]
    if name == b"colr" and payload[:4] == b"nclx":
        return 11
    if name == b"hvcC":
        position = 23
        for _ in range(payload[22]):
            count = struct.unpack_from(">H", payload, position + 1)[0]
            position += 3
            for _ in range(count):
                position += 2 + struct.unpack_from(">H", payload, position)[0]
        # 이미 정리한 파일은 부가 메시지를 뺀 자리가 0 으로 채워져 있다.
        return position if payload[position:].strip(b"\x00") else max(position, len(payload))
    return _HEIC_PROPERTY_SIZES.get(name, len(payload))


def _heic_associations_end(data: bytes, body: int, limit: int) -> int:
    """항목마다 속성 번호를 적은 표(ipma)가 실제로 끝나는 위치."""
    number_size, index_size = 4 if data[body] else 2, 2 if data[body + 3] & 1 else 1
    position = body + 8
    for _ in range(struct.unpack_from(">I", data, body + 4)[0]):
        position += number_size
        if position >= limit:
            raise InvalidImageError("Truncated HEIC property table")
        position += 1 + data[position] * index_size
    return position


def _heic_source_items(data: bytes, body: int, limit: int, visible: set[int]) -> dict[int, list[int]]:
    """남길 그림마다 재료로 쓰는(dimg) 항목 번호."""
    number, size = (">H", 2) if data[body] == 0 else (">I", 4)
    items: dict[int, list[int]] = {}
    total = 0
    for kind, _, start, end in _iso_boxes(data, body + 4, limit):
        if kind != b"dimg":
            continue
        item_id = struct.unpack_from(number, data, start)[0]
        if item_id not in visible:
            continue
        first = start + size + 2
        last = first + struct.unpack_from(">H", data, start + size)[0] * size
        if last > end:
            raise InvalidImageError("Invalid HEIC item reference")
        total += (last - first) // size
        if total > _MAX_PIECES:
            raise InvalidImageError("Too many HEIC item references")
        sources = [value for value, in struct.iter_unpack(number, data[first:last])]
        if not visible.issuperset(sources):
            raise InvalidImageError("Missing HEIC picture data")
        items.setdefault(item_id, []).extend(sources)
    return items


def _heic_extents(data: bytes, boxes: dict[bytes, tuple[int, int]]):
    body, limit = boxes[b"iloc"]
    version = data[body]
    if version > 2:
        raise InvalidImageError("Unsupported HEIC location table")
    offset_size, length_size = data[body + 4] >> 4, data[body + 4] & 15
    base_size, index_size = data[body + 5] >> 4, data[body + 5] & 15 if version else 0
    if not {offset_size, length_size, base_size, index_size} <= {0, 4, 8}:
        raise InvalidImageError("Invalid HEIC location table")
    position = body + 6

    def number(size: int) -> int:
        nonlocal position
        if position + size > limit:
            raise InvalidImageError("Truncated HEIC location table")
        value = int.from_bytes(data[position:position + size], "big")
        position += size
        return value

    located: set[int] = set()
    for _ in range(number(4 if version == 2 else 2)):
        item_id = number(4 if version == 2 else 2)
        if item_id in located:
            raise InvalidImageError("Repeated HEIC item location")
        located.add(item_id)
        if len(located) > _MAX_PIECES:
            raise InvalidImageError("Too many HEIC items")
        method = number(2) & 15 if version else 0
        number(2)
        base = number(base_size)
        if method == 0:
            area_start, area_end = 0, len(data)
        elif method == 1 and b"idat" in boxes:
            area_start, area_end = boxes[b"idat"]
        else:
            raise InvalidImageError("Unsupported HEIC item location")
        for _ in range(number(2)):
            number(index_size)
            first = area_start + base + number(offset_size)
            length = number(length_size)
            # 길이 0 은 "끝까지"라는 뜻이라 그림이 아닌 데이터까지 남길 수 있어 받지 않는다.
            if length == 0 or first + length > area_end:
                raise InvalidImageError("Invalid HEIC item range")
            yield item_id, first, first + length
    if position != limit:
        # 표 뒤에 붙은 내용은 그림이 아니므로 남기지 않는다.
        raise InvalidImageError("Invalid HEIC location table")


_STRIPPERS = {
    "image/jpeg": _strip_jpeg,
    "image/png": _strip_png,
    "image/webp": _strip_webp,
    "image/gif": _strip_gif,
    "image/tiff": _strip_tiff,
    "image/heic": _strip_heic,
}
