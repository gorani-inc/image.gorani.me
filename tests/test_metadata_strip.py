from __future__ import annotations

import hashlib
import io
import shutil
import struct
import subprocess
import tempfile
import time
import tracemalloc
import unittest
import zlib
from http import HTTPStatus
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image, ImageCms, PngImagePlugin

from tests.test_safety import make_settings
from upload_service import image_ops
from upload_service.errors import InvalidImageError
from upload_service.metadata_strip import strip_metadata
from upload_service.server import UploadApplication

SECRET = b"SECRET-LOCATION"


def picture(size=(48, 32), mode="RGB") -> Image.Image:
    image = Image.new(mode, size)
    image.putdata([
        ((x * 5) % 256, (y * 7) % 256, (x * y) % 256, 255 - x)[: len(mode)]
        for y in range(size[1]) for x in range(size[0])
    ])
    return image


def private_exif(orientation: int = 1) -> Image.Exif:
    exif = Image.Exif()
    exif[274] = orientation
    exif[270] = SECRET.decode()
    exif[271] = SECRET.decode()
    exif.get_ifd(34665)[36867] = SECRET.decode()
    gps = exif.get_ifd(34853)
    gps[1], gps[2] = "N", (37.0, 33.0, 12.0)
    gps[29] = SECRET.decode()
    return exif


def encode(image: Image.Image, kind: str, **options) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=kind, **options)
    return buffer.getvalue()


def frames(data: bytes) -> list[bytes]:
    with Image.open(io.BytesIO(data)) as image:
        result = []
        for index in range(getattr(image, "n_frames", 1)):
            image.seek(index)
            result.append(image.convert("RGBA").tobytes())
        return result


def box(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I4s", len(body) + 8, kind) + body


def heic(offset: int, extra: bytes = b"", picture_size: int = 7,
         primary: int = 1, sizes: bytes = b"\x44\x00", copies: int = 0,
         derived: tuple[bytes, ...] = ()) -> bytes:
    entries = b"".join(
        box(b"infe", struct.pack(">IHH4s", 0x02000000, number, 0, kind) + SECRET + b"\x00")
        for number, kind in enumerate((b"hvc1", b"Exif", b"xprv", *derived), 1)
    )
    locations = b"".join(
        struct.pack(">HHHII", number, 0, 1, offset + start, size)
        for number, start, size in ((1, 0, picture_size), (2, 7, len(SECRET)), (3, 7 + len(SECRET), len(SECRET)))
    )
    locations += struct.pack(">HHH", 4, 0, copies) + struct.pack(">II", offset, 1) * copies if copies else b""
    meta = b"\x00" * 4 + b"".join((
        box(b"pitm", b"\x00" * 4 + struct.pack(">H", primary)),
        box(b"hdlr", b"\x00" * 8 + b"pict" + b"\x00" * 12 + SECRET),
        box(b"iinf", b"\x00" * 4 + struct.pack(">H", 3 + len(derived)) + entries),
        box(b"iloc", b"\x00" * 4 + sizes + struct.pack(">H", 4 if copies else 3) + locations),
        box(b"iprp", box(b"ipco", box(b"irot", b"\x01") + box(b"udes", SECRET)) + box(b"ipma", b"\x00" * 8)),
        box(b"uuid", SECRET),
        extra,
    ))
    return box(b"ftyp", b"heic\x00\x00\x00\x00") + box(b"meta", meta) + box(
        b"mdat", b"PICTURE" + SECRET * 3
    )


class MetadataStripTests(unittest.TestCase):
    def assert_clean(self, before: bytes, after: bytes, orientation: int = 1) -> None:
        self.assertIn(SECRET, before)
        self.assertNotIn(SECRET, after)
        self.assertEqual(frames(before), frames(after))
        with Image.open(io.BytesIO(after)) as image:
            exif = image.getexif()
            self.assertEqual(exif.get(274, 1), orientation)
            self.assertFalse(exif.get_ifd(34853))
            self.assertFalse(exif.get_ifd(34665))

    def test_jpeg_keeps_pixels_colour_profile_and_orientation(self) -> None:
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        for progressive in (False, True):
            with self.subTest(progressive=progressive):
                before = encode(
                    picture(), "JPEG", exif=private_exif(6), icc_profile=profile,
                    comment=SECRET, xmp=SECRET, progressive=progressive,
                )
                after = strip_metadata(before, "image/jpeg", 6)
                self.assert_clean(before, after, 6)
                with Image.open(io.BytesIO(after)) as image:
                    self.assertEqual(image.info["icc_profile"], profile)

    def test_jpeg_drops_data_after_the_end_marker_and_unknown_segments(self) -> None:
        jpeg = encode(picture(), "JPEG")
        maker = b"\xff\xeb" + struct.pack(">H", len(SECRET) + 2) + SECRET
        before = jpeg[:2] + maker + jpeg[2:] + b"ftypmp42" + SECRET
        self.assert_clean(before, strip_metadata(before, "image/jpeg"))

    def test_jpeg_without_an_end_marker_is_still_accepted(self) -> None:
        jpeg = encode(picture(), "JPEG")
        self.assertEqual(strip_metadata(jpeg[:-2], "image/jpeg"), strip_metadata(jpeg, "image/jpeg"))

    def test_png_drops_text_exif_and_trailing_data(self) -> None:
        text = PngImagePlugin.PngInfo()
        text.add_text("Location", SECRET.decode())
        text.add_itxt("XML:com.adobe.xmp", SECRET.decode())
        private = b"prVt" + SECRET
        chunk = struct.pack(">I", len(SECRET)) + private + struct.pack(">I", zlib.crc32(private))
        before = encode(picture(mode="RGBA"), "PNG", exif=private_exif(8), pnginfo=text)
        before = before[:33] + chunk + before[33:] + SECRET
        self.assert_clean(before, strip_metadata(before, "image/png", 8), 8)

    def test_png_drops_profile_and_palette_names_but_keeps_the_profile(self) -> None:
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        plain = encode(picture(), "PNG")

        def with_chunks(*chunks: tuple[bytes, bytes]) -> bytes:
            return plain[:33] + b"".join(
                struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))
                for kind, body in chunks
            ) + plain[33:]

        named = SECRET + b"\x00\x00" + zlib.compress(profile)
        for payload in (named, named + SECRET):
            before = with_chunks((b"iCCP", payload), (b"sPLT", SECRET + b"\x00\x08" + b"\x00" * 6))
            after = strip_metadata(before, "image/png")
            self.assert_clean(before, after)
            with Image.open(io.BytesIO(after)) as image:
                image.load()
                self.assertEqual(image.info["icc_profile"], profile)
        # 끝까지 풀리지 않는 프로필은 다른 내용일 수 있으므로 버린다.
        for payload in (SECRET + b"\x00\x00" + SECRET, named[:-8], SECRET):
            self.assertEqual(strip_metadata(with_chunks((b"iCCP", payload)), "image/png"), plain)

    def test_png_with_data_after_the_picture_is_rejected(self) -> None:
        def chunk(kind: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

        def png(*chunks: tuple[bytes, bytes], interlaced: int = 0) -> bytes:
            header = struct.pack(">IIBBBBB", 9, 5, 8, 2, 0, 0, interlaced)
            return b"".join((b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", header), *(chunk(*item) for item in chunks), chunk(b"IEND", b"")))

        rows = b"\x00" * (5 * (1 + 9 * 3))
        # 9x5 를 비월 주사로 나누면 단계마다 (너비, 줄 수)가 이렇게 된다.
        laced = b"".join(b"\x00" * (lines * (1 + width * 3)) for width, lines in ((2, 1), (1, 1), (3, 1), (2, 2), (5, 1), (4, 3), (9, 2)))
        stream = zlib.compress(rows)
        control = struct.pack(">IIIIHHBB", 9, 5, 0, 0, 1, 10, 0, 0)

        def moving(second: bytes) -> bytes:
            return png(
                (b"acTL", struct.pack(">II", 2, 0)), (b"fcTL", struct.pack(">I", 0) + control), (b"IDAT", stream),
                (b"fcTL", struct.pack(">I", 1) + control), (b"fdAT", struct.pack(">I", 2) + second),
            )

        for data in (
            png((b"IDAT", stream)), png((b"IDAT", stream[:5]), (b"IDAT", stream[5:]), (b"IDAT", b"")),
            png((b"IDAT", zlib.compress(laced)), interlaced=1), moving(stream),
        ):
            self.assertEqual(strip_metadata(data, "image/png"), data)
            self.assertEqual(len(frames(data)), 2 if b"acTL" in data else 1)
        for place in ((9, 6, 0, 0), (10, 5, 0, 0), (9, 5, 1, 0), (9, 5, 0, 1)):
            outside = moving(stream).replace(struct.pack(">I", 1) + control, struct.pack(">5I", 1, *place) + control[16:])
            with self.subTest(place=place), self.assertRaisesRegex(InvalidImageError, "outside the image"):
                strip_metadata(outside, "image/png")
        for name, data in {
            "same chunk": png((b"IDAT", stream + SECRET)),
            "next chunk": png((b"IDAT", stream), (b"IDAT", SECRET)),
            "inside the stream": png((b"IDAT", zlib.compress(rows + SECRET))),
            "inside an interlaced stream": png((b"IDAT", zlib.compress(laced + SECRET)), interlaced=1),
            "animation frame": moving(stream + SECRET),
        }.items():
            with self.subTest(name), self.assertRaisesRegex(InvalidImageError, "after PNG image"):
                strip_metadata(data, "image/png")

    def test_data_in_blocks_sized_by_their_contents_is_rejected(self) -> None:
        def chunk(kind: bytes, body: bytes) -> bytes:
            return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body))

        colours = b"\x01\x02\x03" * 2
        for colour, kind, body in (
            (0, b"sBIT", b"\x08"), (2, b"sBIT", b"\x08" * 3), (3, b"sBIT", b"\x08" * 3), (4, b"sBIT", b"\x08" * 2),
            (6, b"sBIT", b"\x08" * 4), (0, b"bKGD", b"\x00" * 2), (2, b"bKGD", b"\x00" * 6), (3, b"bKGD", b"\x00"),
            (0, b"tRNS", b"\x00" * 2), (2, b"tRNS", b"\x00" * 6), (3, b"tRNS", b"\x00" * 2), (3, b"hIST", b"\x00" * 4),
        ):
            def png(*extra: bytes) -> bytes:
                rows = b"\x00" * (1 + {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[colour])
                return b"".join((
                    b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, colour, 0, 0, 0)),
                    chunk(b"PLTE", colours) if colour == 3 else b"", *extra,
                    chunk(b"IDAT", zlib.compress(rows)), chunk(b"IEND", b""),
                ))

            plain = png(chunk(kind, body))
            with self.subTest(colour=colour, kind=kind):
                self.assertEqual(strip_metadata(plain, "image/png"), plain)
                with self.assertRaisesRegex(InvalidImageError, "PNG chunk size"):
                    strip_metadata(png(chunk(kind, body + SECRET)), "image/png")
                with self.assertRaisesRegex(InvalidImageError, "Repeated PNG"):
                    strip_metadata(png(chunk(kind, body), chunk(kind, body)), "image/png")
        palette = encode(picture().convert("P"), "PNG")
        at = palette.index(b"PLTE") - 4
        end = at + 12 + struct.unpack_from(">I", palette, at)[0]
        with self.assertRaisesRegex(InvalidImageError, "PNG chunk size"):
            strip_metadata(palette[:at] + chunk(b"PLTE", b"\x00" * 768 + SECRET) + palette[end:], "image/png")

        jpeg = encode(picture(), "JPEG")
        for marker in (b"\xff\xc0", b"\xff\xc4", b"\xff\xda", b"\xff\xdb"):
            at = jpeg.index(marker) + 2
            length = struct.unpack_from(">H", jpeg, at)[0]
            changed = jpeg[:at] + struct.pack(">H", length + len(SECRET)) + jpeg[at + 2:at + length] + SECRET + jpeg[at + length:]
            with self.subTest(marker=marker), self.assertRaisesRegex(InvalidImageError, "JPEG segment size"):
                strip_metadata(changed, "image/jpeg")

        # 되풀이된 머리말은 하나만 남긴다.
        jfif = jpeg[2:4 + struct.unpack_from(">H", jpeg, 4)[0]]
        adobe = b"\xff\xee\x00\x0eAdobe" + b"\x00" * 7
        extra = jfif[:9] + SECRET[:7] + b"\x00\x00"
        self.assertEqual(jfif[4:9], b"JFIF\x00")
        cleaned = strip_metadata(jpeg[:2] + jfif + extra * 3 + (adobe[:9] + SECRET[:7]) * 3 + jpeg[2:], "image/jpeg")
        self.assertNotIn(SECRET[:7] + b"\x00\x00", cleaned)
        self.assertEqual((cleaned.count(b"JFIF\x00"), cleaned.count(b"Adobe")), (1, 1))

        # 산술 부호화 JPEG 는 받지 않는다.
        table = jpeg.index(b"\xff\xdb")
        frame = jpeg.index(b"\xff\xc0")
        for changed in (
            jpeg[:table] + b"\xff\xcc" + struct.pack(">H", len(SECRET) + 2) + SECRET + jpeg[table:],
            jpeg[:frame] + b"\xff\xc9" + jpeg[frame + 2:],
        ):
            with self.assertRaisesRegex(InvalidImageError, "Unsupported JPEG marker"):
                strip_metadata(changed, "image/jpeg")

        webp = encode(picture(), "WEBP", lossless=True)
        moving = encode(
            picture(), "WEBP", lossless=True, save_all=True,
            append_images=[picture().transpose(Image.Transpose.ROTATE_180)],
        )
        hidden = b"VP8L" + struct.pack("<I", len(SECRET) + 1) + SECRET + b"\x00"
        frame = moving.index(b"ANMF")
        inner = frame + 8 + struct.unpack_from("<I", moving, frame + 4)[0]
        for data in (
            webp + hidden,
            moving[:frame + 4] + struct.pack("<I", inner - frame - 8 + len(hidden)) + moving[frame + 8:inner]
            + hidden + moving[inner:],
        ):
            data = data[:4] + struct.pack("<I", len(data) - 8) + data[8:]
            with self.assertRaisesRegex(InvalidImageError, "Repeated WebP"):
                strip_metadata(data, "image/webp")

        hevc = b"\x01" + b"\x00" * 21 + b"\x01" + b"\x20\x00\x01\x00\x02ab"
        plain = heic(heic(0).index(b"PICTURE"))
        for name, body in (
            (b"pixi", b"\x00" * 4 + b"\x03\x08\x08\x08"), (b"colr", b"nclx" + b"\x00" * 7),
            (b"hvcC", hevc), (b"colr", b"prof" + ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()),
        ):
            for payload, accepted in ((body, True), (body + SECRET, False)):
                # 뒤의 자리를 옮기지 않도록, 지워지는 속성(udes) 자리에 같은 크기로 넣는다.
                grown = len(box(name, payload)) - len(box(b"udes", SECRET))
                data = plain.replace(box(b"udes", SECRET), box(name, payload), 1)
                for outer in (b"meta", b"iprp", b"ipco"):
                    at = data.index(outer) - 4
                    data = data[:at] + struct.pack(">I", struct.unpack_from(">I", data, at)[0] + grown) + data[at + 4:]
                table = data.index(b"iloc") + 12
                for entry in range(3):
                    at = table + entry * 14 + 6
                    data = data[:at] + struct.pack(">I", struct.unpack_from(">I", data, at)[0] + grown) + data[at + 4:]
                with self.subTest(name=name, accepted=accepted):
                    if name == b"colr" and payload[:4] == b"prof":
                        cleaned = strip_metadata(data, "image/heic")
                        self.assertIn(box(name, body + b"\x00" * (len(payload) - len(body))), cleaned)
                        self.assertNotIn(SECRET, cleaned)
                    elif accepted:
                        self.assertIn(box(name, payload), strip_metadata(data, "image/heic"))
                    else:
                        with self.assertRaisesRegex(InvalidImageError, "HEIC property size"):
                            strip_metadata(data, "image/heic")

    def test_files_split_into_many_pieces_do_not_use_much_memory(self) -> None:
        amount = 600_000
        jpeg, png, gif = (encode(picture((8, 8)).convert(mode), kind) for mode, kind in (("RGB", "JPEG"), ("RGB", "PNG"), ("P", "GIF")))
        webp = encode(picture((8, 8)), "WEBP", lossless=True)
        webp = webp[:12] + (b"ANMF\x10\x00\x00\x00" + b"\x00" * 16) * amount + webp[12:]
        colours = 13 + (3 << ((gif[10] & 7) + 1))
        links = box(b"iref", b"\x00" * 4 + box(b"cdsc", struct.pack(">HHH", 2, 1, 1)) * amount)
        numbers = struct.pack(">600000I", *range(100_000, 700_000))
        # 한 상자에 담을 수 있는 번호는 65,535개라 여러 상자로 나눈다.
        sources = box(b"iref", b"\x01" + b"\x00" * 3 + b"".join(
            box(b"dimg", struct.pack(">IH", 1, 60_000) + numbers[at:at + 240_000]) for at in range(0, len(numbers), 240_000)
        ))
        repeated = box(b"iref", b"\x01" + b"\x00" * 3 + box(
            b"dimg", struct.pack(">IH", 1, 60_000) + struct.pack(">I", 1) * 60_000) * 10)
        items = heic(0)
        entry = box(b"infe", b"\x03\x00\x00\x00" + struct.pack(">IH4s", 9, 0, b"hvc1"))
        many_items = b"".join(entry[:12] + struct.pack(">I", number) + entry[16:] for number in range(10, amount + 10))
        for outer in (b"meta", b"iinf"):
            at = items.index(outer) - 4
            items = items[:at] + struct.pack(">I", struct.unpack_from(">I", items, at)[0] + len(many_items)) + items[at + 4:]
        at = items.index(b"iinf") + 10
        items = items[:at] + many_items + items[at:]
        empty = struct.pack(">I", 0) + b"IDAT" + struct.pack(">I", zlib.crc32(b"IDAT"))
        # 이름이 모두 다른, 버리는 보조 청크.
        named = b"".join(
            struct.pack(">I", 0) + kind + struct.pack(">I", zlib.crc32(kind))
            for kind in (b"z" + number.to_bytes(3, "big") for number in range(amount))
        )
        # 페이지마다 같은 하위 디렉터리 100개를 가리키는 TIFF.
        plain = encode(picture((8, 8)), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        page = plain[offset + 2:offset + 2 + count * 12] + struct.pack("<HHII", 330, 4, 100, len(plain))
        shared = plain + struct.pack("<100I", *range(1_000, 1_100))
        shared = bytearray(shared[:4] + struct.pack("<I", len(shared)) + shared[8:])
        for _ in range(30_000):
            shared += struct.pack("<H", count + 1) + page + struct.pack("<I", len(shared) + len(page) + 6)
        shared[-4:] = b"\x00" * 4
        boxes = box(b"idat", b"") * amount
        for name, content_type, data, accepted in (
            ("png names", "image/png", png[:33] + named + png[33:], False),
            ("tiff children", "image/tiff", bytes(shared), False),
            ("jpeg", "image/jpeg", jpeg[:2] + b"\xff\xdd\x00\x04\x00\x00" * amount + jpeg[2:], False),
            ("jpeg header", "image/jpeg", jpeg[:2] + b"\xff\xe0\x00\x10JFIF\x00" + b"\x01" * 7 + b"\x00\x00" + (
                b"\xff\xe0\x00\x10JFIF\x00" + b"\x02" * 9) * amount + jpeg[2:], True),
            ("heic data", "image/heic", heic(heic(0).index(b"PICTURE")) + box(b"mdat", b"") * amount, False),
            ("png", "image/png", png[:33] + empty * amount + png[33:], False),
            ("webp", "image/webp", webp[:4] + struct.pack("<I", len(webp) - 8) + webp[8:], False),
            ("gif", "image/gif", gif[:colours] + b"\x21\xf9\x04\x00\x00\x00\x00\x00" * amount + gif[colours:], False),
            ("gif profile", "image/gif",
             gif[:colours] + b"\x21\xff\x0bICCRGBG1012" + b"\x02AB" * amount + b"\x00" + gif[colours:], True),
            ("heic repeated sources", "image/heic", heic(heic(0, repeated).index(b"PICTURE"), repeated), False),
            ("heic items", "image/heic", items, False),
            ("heic", "image/heic", heic(heic(0, links).index(b"PICTURE"), links), True),
        ):
            tracemalloc.start()
            try:
                if accepted:
                    strip_metadata(data, content_type)
                else:
                    with self.assertRaisesRegex(InvalidImageError, "Too many"):
                        strip_metadata(data, content_type)
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            with self.subTest(name):
                self.assertLess(peak, len(data) * 4 + 20_000_000)

        for extra, message in ((sources, "Missing HEIC picture data"), (boxes, "Repeated HEIC metadata box")):
            data = heic(heic(0, extra).index(b"PICTURE"), extra)
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(InvalidImageError, message):
                    strip_metadata(data, "image/heic")
                peak = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            with self.subTest(message):
                self.assertLess(peak, len(data) * 4 + 20_000_000)

    def test_webp_drops_exif_and_xmp_but_keeps_orientation_and_animation(self) -> None:
        still = encode(picture(mode="RGBA"), "WEBP", lossless=True, exif=private_exif(3), xmp=SECRET)
        self.assert_clean(still, strip_metadata(still, "image/webp", 3), 3)
        moving = encode(
            picture(), "WEBP", lossless=True, save_all=True, exif=private_exif(), xmp=SECRET,
            append_images=[picture().transpose(Image.Transpose.ROTATE_180)],
        )
        after = strip_metadata(moving, "image/webp")
        self.assertEqual(len(frames(after)), 2)
        self.assert_clean(moving, after)

    def test_gif_drops_comments_but_keeps_animation(self) -> None:
        before = encode(
            picture().convert("P"), "GIF", save_all=True, loop=0, duration=70, comment=SECRET,
            append_images=[picture().transpose(Image.Transpose.ROTATE_180).convert("P")],
        )
        after = strip_metadata(before, "image/gif")
        self.assert_clean(before, after)
        with Image.open(io.BytesIO(after)) as image:
            self.assertEqual((image.info["loop"], image.info["duration"]), (0, 70))

    def test_gif_drops_data_hidden_in_kept_extensions(self) -> None:
        clean = encode(
            picture().convert("P"), "GIF", save_all=True, loop=3, duration=70,
            append_images=[picture().transpose(Image.Transpose.ROTATE_180).convert("P")],
        )
        hidden = bytes((len(SECRET),)) + SECRET
        loop = b"\x21\xff\x0bNETSCAPE2.0\x03\x01\x03\x00"
        control = clean.index(b"\x21\xf9\x04")
        self.assertIn(loop + b"\x00", clean)
        for name, before in {
            "extra loop block": clean.replace(loop, loop + hidden),
            "block before the loop count": clean.replace(loop, loop[:14] + hidden + loop[14:]),
            "extra control block": clean[:control + 7] + hidden + clean[control + 7:],
            "long control block": (
                clean[:control + 2] + bytes((4 + len(SECRET),)) + clean[control + 3:control + 7] + SECRET
                + clean[control + 7:]
            ),
            "long application name": clean.replace(
                loop, b"\x21\xff" + bytes((11 + len(SECRET),)) + b"ICCRGBG1012" + SECRET + b"\x00" + loop
            ),
        }.items():
            with self.subTest(name):
                self.assertIn(SECRET, before)
                self.assertEqual(strip_metadata(before, "image/gif"), strip_metadata(clean, "image/gif"))
        self.assertEqual(frames(strip_metadata(clean, "image/gif")), frames(clean))

    def test_gif_keeps_the_colour_profile(self) -> None:
        plain = encode(picture().convert("P"), "GIF")
        start = 13 + (3 << ((plain[10] & 7) + 1))
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()

        def with_profile(value: bytes) -> bytes:
            pieces = [value[at:at + 255] for at in range(0, len(value), 255)]
            blocks = b"".join(bytes((len(piece),)) + piece for piece in pieces)
            return plain[:start] + b"\x21\xff\x0bICCRGBG1012" + blocks + b"\x00" + plain[start:]

        kept = strip_metadata(with_profile(profile), "image/gif")
        self.assertIn(with_profile(profile)[start:-len(plain) + start], kept)
        self.assertEqual(strip_metadata(with_profile(profile + SECRET), "image/gif"), kept)
        self.assertEqual(strip_metadata(with_profile(SECRET * 20), "image/gif"), strip_metadata(plain, "image/gif"))
        # 하위 블록이 아주 많아도 이어 붙이는 시간이 제곱으로 늘지 않는다.
        many = plain[:start] + b"\x21\xff\x0bICCRGBG1012" + b"\x01A" * 3_000_000 + b"\x00" + plain[start:]
        began = time.process_time()
        self.assertEqual(strip_metadata(many, "image/gif"), strip_metadata(plain, "image/gif"))
        self.assertLess(time.process_time() - began, 10)

    def test_data_after_the_colour_profile_is_dropped(self) -> None:
        profile = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        for kind, content_type in (("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp"), ("TIFF", "image/tiff")):
            # 두 번째 경우는 JPEG 에서 여러 구간으로 나뉜다.
            for extra in (SECRET, SECRET * 9000):
                before = encode(picture(), kind, icc_profile=profile + extra)
                after = strip_metadata(before, content_type)
                with self.subTest(kind=kind, extra=len(extra)), Image.open(io.BytesIO(after)) as image:
                    self.assertNotIn(SECRET, after)
                    self.assertEqual(image.info["icc_profile"].rstrip(b"\x00"), profile.rstrip(b"\x00"))
                    self.assertEqual(frames(after), frames(before))
            broken = strip_metadata(encode(picture(), kind, icc_profile=SECRET * 20), content_type)
            with self.subTest(kind=kind, broken=True), Image.open(io.BytesIO(broken)) as image:
                self.assertNotIn(SECRET, broken)
                self.assertFalse(image.info.get("icc_profile"))
                self.assertEqual(frames(broken), frames(encode(picture(), kind)))
        # 번호가 맞지 않거나 번호로 셀 수 없이 많은 조각은 버린다.
        plain = encode(picture(), "JPEG")
        part = b"\xff\xe2" + struct.pack(">H", 16 + len(SECRET)) + b"ICC_PROFILE\x00\x01\x01" + SECRET
        for amount in (2, 300):
            self.assertEqual(strip_metadata(plain[:2] + part * amount + plain[2:], "image/jpeg"), strip_metadata(plain, "image/jpeg"))
        # HEIC 속성은 순서로 가리키므로, 잘못된 프로필의 자리는 빈 상자로 남긴다.
        for kind in (b"prof", b"xprv"):
            broken = heic(heic(0).index(b"PICTURE")).replace(box(b"udes", SECRET), box(b"colr", kind + SECRET[:11]))
            with self.subTest(kind=kind):
                cleaned = strip_metadata(broken, "image/heic")
                self.assertNotIn(SECRET[:11], cleaned)
                self.assertIn(box(b"irot", b"\x01") + box(b"free", b"\x00" * len(SECRET)), cleaned)
        # 종류를 적을 자리도 없는 짧은 상자는 다음 상자를 건드리지 않고 비운다.
        short = box(b"colr", b"ab") + box(b"free", b"\x00" * 5)
        cleaned = strip_metadata(heic(heic(0).index(b"PICTURE")).replace(box(b"udes", SECRET), short), "image/heic")
        self.assertIn(box(b"free", b"\x00" * 2) + box(b"free", b"\x00" * 5), cleaned)
        large = profile + b"\x07" * 150_000
        large = struct.pack(">I", len(large)) + large[4:]
        with Image.open(io.BytesIO(strip_metadata(encode(picture(), "JPEG", icc_profile=large), "image/jpeg"))) as image:
            self.assertEqual(image.info["icc_profile"], large)

    def test_tiff_blanks_private_tags_on_every_page(self) -> None:
        for compression in (None, "tiff_lzw"):
            with self.subTest(compression=compression):
                before = encode(
                    picture(), "TIFF", exif=private_exif(6), save_all=True, compression=compression,
                    append_images=[picture((20, 20))],
                )
                after = strip_metadata(before, "image/tiff", 6)
                self.assertEqual(len(after), len(before))
                self.assert_clean(before, after, 6)

    def test_jpeg_cut_before_the_scan_is_rejected_without_other_errors(self) -> None:
        plain = encode(picture(), "JPEG", exif=private_exif(), icc_profile=b"profile" * 8)
        adobe = b"Adobe" + struct.pack(">HHHB", 100, 0, 0, 1)
        jpeg = plain[:2] + b"\xff\xee" + struct.pack(">H", len(adobe) + 2) + adobe + plain[2:]
        self.assertIn(b"ICC_PROFILE", jpeg)
        scan = jpeg.rindex(b"\xff\xda") + 2
        scan += struct.unpack_from(">H", jpeg, scan)[0]
        # 그림 데이터가 시작된 뒤에 잘린 파일은 받으므로, 그 앞까지만 자른다.
        for size in range(scan):
            with self.subTest(size=size), self.assertRaises(InvalidImageError):
                strip_metadata(jpeg[:size], "image/jpeg")
        strip_metadata(jpeg, "image/jpeg")

    def test_jpeg_keeps_colour_transform_from_a_long_adobe_segment(self) -> None:
        # 색 변환 값 0 은 YCbCr 이 아니라 RGB 라는 뜻이라, 잃으면 색이 달라진다.
        adobe = b"Adobe" + struct.pack(">HHHB", 100, 0, 0, 0)
        plain = encode(picture(), "JPEG")
        jfif_end = 4 + struct.unpack_from(">H", plain, 4)[0]
        before = (
            plain[:2] + b"\xff\xee" + struct.pack(">H", len(adobe + SECRET) + 2) + adobe + SECRET + plain[jfif_end:]
        )
        self.assertNotEqual(frames(before), frames(plain))
        self.assert_clean(before, strip_metadata(before, "image/jpeg"))

    def test_jpeg_with_reserved_markers_is_rejected(self) -> None:
        plain = encode(picture(), "JPEG")
        for marker in (0x02, 0xBF, 0xC8, 0xDE, 0xF0, 0xFD):
            segment = bytes((0xFF, marker)) + struct.pack(">H", len(SECRET) + 2) + SECRET
            with self.subTest(marker=marker), self.assertRaises(InvalidImageError):
                strip_metadata(plain[:2] + segment + plain[2:], "image/jpeg")

    def test_tiff_drops_unreferenced_data_and_embedded_previews(self) -> None:
        plain = encode(picture(), "TIFF")
        preview = encode(picture(), "JPEG", exif=private_exif())
        # 첫 디렉터리를 파일 끝에 다시 써서 미리보기(513·514)와 빈 설명 태그(개수 0)를 더한다.
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = plain[offset + 2:offset + 2 + count * 12]
        entries += struct.pack("<HHII", 513, 4, 1, len(plain)) + struct.pack("<HHII", 514, 4, 1, len(preview))
        entries += struct.pack("<HHII", 270, 2, 0, 0)
        before = bytearray(plain + preview + SECRET)
        struct.pack_into("<I", before, 4, len(before))
        before += struct.pack("<H", count + 3) + entries + b"\x00" * 4 + SECRET
        after = strip_metadata(bytes(before), "image/tiff")
        self.assert_clean(bytes(before), after)
        self.assertNotIn(preview[:20], after)

    def test_tiff_whose_main_picture_is_in_a_child_directory_is_rejected(self) -> None:
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = b"".join(
            plain[start:start + 12] for start in range(offset + 2, offset + 2 + count * 12, 12)
            if plain[start:start + 2] != struct.pack("<H", 254)
        )

        def tiff(subfile_type: int, child: bool, width: int = 48) -> bytes:
            added = struct.pack("<HHII", 254, 4, 1, subfile_type) + entries.replace(
                struct.pack("<HHII", 256, 4, 1, 48), struct.pack("<HHII", 256, 4, 1, width)
            )
            if child:
                added += struct.pack("<HHII", 330, 4, 1, offset)
            data = bytearray(plain)
            struct.pack_into("<I", data, 4, len(data))
            return bytes(data) + struct.pack("<H", len(added) // 12) + added + b"\x00" * 4

        with self.assertRaises(InvalidImageError):
            strip_metadata(tiff(1, child=True), "image/tiff")
        # 축소본이라는 표시가 없어도 하위 그림이 더 크면 본 그림을 잃는다.
        smaller = tiff(0, child=True, width=24)
        with self.assertRaisesRegex(InvalidImageError, "child directory"):
            strip_metadata(smaller, "image/tiff")
        # 뒤에 더 큰 페이지가 있어도, 하위 그림은 그것이 속한 페이지와 비교한다.
        larger = len(smaller)
        paged = smaller[:-4] + struct.pack("<I", larger) + struct.pack("<H", len(entries) // 12) + entries.replace(
            struct.pack("<HHII", 257, 4, 1, 32), struct.pack("<HHII", 257, 4, 1, 99)
        ) + b"\x00" * 4
        with self.assertRaisesRegex(InvalidImageError, "child directory"):
            strip_metadata(paged, "image/tiff")
        # 크기가 다른 두 페이지가 같은 하위 그림을 가리키면, 페이지 순서와 관계없이 작은 쪽과 비교한다.
        def page(width: int, height: int, following: int) -> bytes:
            body = entries.replace(
                struct.pack("<HHII", 256, 4, 1, 48), struct.pack("<HHII", 256, 4, 1, width)
            ).replace(struct.pack("<HHII", 257, 4, 1, 32), struct.pack("<HHII", 257, 4, 1, height))
            body += struct.pack("<HHII", 330, 4, 1, offset)
            return struct.pack("<H", len(body) // 12) + body + struct.pack("<I", following)

        for sizes in (((24, 32), (48, 99)), ((48, 99), (24, 32))):
            first = page(*sizes[0], 0)
            shared = bytearray(plain) + page(*sizes[0], len(plain) + len(first)) + page(*sizes[1], 0)
            struct.pack_into("<I", shared, 4, len(plain))
            with self.subTest(sizes=sizes), self.assertRaisesRegex(InvalidImageError, "child directory"):
                strip_metadata(bytes(shared), "image/tiff")
        # 본 그림이 첫 디렉터리에 있으면 하위 축소본만 버리고 받는다.
        for data in (tiff(0, child=True), tiff(1, child=False)):
            self.assertEqual(frames(strip_metadata(data, "image/tiff")), frames(plain))

    def test_tiff_picture_covering_values_of_a_child_picture_is_rejected(self) -> None:
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = [plain[start:start + 12] for start in range(offset + 2, offset + 2 + count * 12, 12)]

        def tiff(
            child_tag: bytes, value: bytes, start: int, size: int, *page_tags: bytes, parent: int = 0, width: int = 8, nested: bool = False
        ) -> bytes:
            """그림, 태그 값, 작은 하위 그림, 페이지 순서로 놓는다. 그림 데이터의 구간은 (start, size).

            parent 가 있으면 페이지는 그 태그로 빈 디렉터리를 가리키고, 하위 그림은 그 디렉터리의 다음에 이어진다.
            nested 면 다음에 이어지는 대신 그 디렉터리의 330번 태그가 하위 그림을 가리킨다.
            """
            body = plain + value
            child = struct.pack("<HHIIHHII", 256, 4, 1, width, 257, 4, 1, 99 if width > 48 else 8) + child_tag
            page = [entry for entry in entries if struct.unpack_from("<H", entry)[0] not in {273, 279}]
            page += [struct.pack("<HHII", 273, 4, 1, start), struct.pack("<HHII", 279, 4, 1, size), *page_tags]
            page.append(struct.pack("<HHII", parent or 330, 4, 1, len(body)))
            if parent:
                following = len(body) + 18
                body += struct.pack("<HHHII", 1, 330 if nested else 256, 4, 1, following if nested else 1)
                body += struct.pack("<I", 0 if nested else following)
            page.sort(key=lambda entry: struct.unpack_from("<H", entry)[0])
            body += struct.pack("<H", len(child) // 12) + child + b"\x00" * 4
            return (
                body[:4] + struct.pack("<I", len(body)) + body[8:]
                + struct.pack("<H", len(page)) + b"".join(page) + b"\x00" * 4
            )

        strips = {struct.unpack_from("<H", entry)[0]: struct.unpack_from("<I", entry, 8)[0] for entry in entries}
        start, size = strips[273], strips[279]
        for tag, kind, amount, value in (
            (282, 2, len(SECRET), SECRET), (258, 3, 8, SECRET.ljust(16, b"\x00")), (34675, 7, len(SECRET), SECRET),
            (320, 3, 8, SECRET.ljust(16, b"\x00")), (270, 2, len(SECRET), SECRET),
        ):
            child = struct.pack("<HHII", tag, kind, amount, len(plain))
            with self.subTest(tag=tag):
                cleaned = strip_metadata(tiff(child, value, start, size), "image/tiff")
                self.assertNotIn(SECRET, cleaned)
                self.assertEqual(frames(cleaned), frames(plain))
                with self.assertRaisesRegex(InvalidImageError, "overlaps"):
                    strip_metadata(tiff(child, value, start, len(plain) + len(value) - start), "image/tiff")
            # 하위 디렉터리의 다음에 이어진 디렉터리와, 두 단계 아래의 그림.
            for parent, nested in ((330, False), (34665, False), (330, True)):
                options = {"parent": parent, "nested": nested}
                with self.subTest(tag=tag, **options):
                    cleaned = strip_metadata(tiff(child, value, start, size, **options), "image/tiff")
                    self.assertNotIn(SECRET, cleaned)
                    with self.assertRaisesRegex(InvalidImageError, "overlaps"):
                        strip_metadata(
                            tiff(child, value, start, len(plain) + len(value) - start, **options), "image/tiff"
                        )
        with self.assertRaisesRegex(InvalidImageError, "child directory"):
            strip_metadata(tiff(b"", b"", start, size, parent=330, width=99), "image/tiff")
        # 색 정보 값을 본 그림과 함께 쓰는 하위 그림은 받는다.
        points = struct.pack("<12I", *(1, 3) * 6)
        shared = struct.pack("<HHII", 319, 5, 6, len(plain))
        for options in ({}, {"parent": 330}, {"parent": 330, "nested": True}):
            with self.subTest(options):
                cleaned = strip_metadata(tiff(shared, points, start, size, shared, **options), "image/tiff")
                self.assertIn(points, cleaned)
                self.assertEqual(frames(cleaned), frames(plain))

    def test_tiff_directory_used_as_picture_and_as_information_is_rejected(self) -> None:
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = plain[offset + 2:offset + 2 + count * 12]

        def tiff(picture_next: bool, information_next: bool) -> bytes:
            """330번 태그의 A 와 EXIF 태그의 B 가, 다음 위치로 본 그림보다 큰 C 에 이어진다."""
            first = len(plain)
            second, large = first + 18, first + 36
            body = plain[:4] + struct.pack("<I", first + 66) + plain[8:]
            for linked in (picture_next, information_next):
                body += struct.pack("<HHHII", 1, 256, 4, 1, 1) + struct.pack("<I", large if linked else 0)
            body += struct.pack("<HHHIIHHII", 2, 256, 4, 1, 999, 257, 4, 1, 999) + b"\x00" * 4
            tags = struct.pack("<HHII", 330, 4, 1, first) + struct.pack("<HHII", 34665, 4, 1, second)
            return body + struct.pack("<H", count + 2) + entries + tags + b"\x00" * 4

        self.assertEqual(frames(strip_metadata(tiff(False, True), "image/tiff")), frames(plain))
        with self.assertRaisesRegex(InvalidImageError, "child directory"):
            strip_metadata(tiff(True, False), "image/tiff")
        with self.assertRaisesRegex(InvalidImageError, "two ways"):
            strip_metadata(tiff(True, True), "image/tiff")
        # 가리키는 태그의 순서를 바꿔도 같다.
        data = tiff(True, True)
        swapped = data[:-28] + data[-16:-4] + data[-28:-16] + data[-4:]
        with self.assertRaisesRegex(InvalidImageError, "two ways"):
            strip_metadata(swapped, "image/tiff")

    def test_tiff_with_unreadable_image_tags_is_rejected(self) -> None:
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        starts = {
            struct.unpack_from("<H", plain, start)[0]: start
            for start in range(offset + 2, offset + 2 + struct.unpack_from("<H", plain, offset)[0] * 12, 12)
        }

        def changed(*edits: tuple[int, int, int]) -> bytes:
            data = bytearray(plain)
            for tag, position, value in edits:
                struct.pack_into("<H", data, starts[tag] + position, value)
            return bytes(data)

        for name, data in {
            "compression is not a number": changed((259, 2, 1)),
            "image tables are not numbers": changed((273, 2, 7), (279, 2, 7)),
            "image tables are missing": changed((273, 0, 270), (279, 0, 271)),
            "compression is repeated": changed((262, 0, 259)),
        }.items():
            with self.subTest(name), self.assertRaises(InvalidImageError):
                strip_metadata(data, "image/tiff")

    def test_tiff_tags_with_wrong_types_or_counts_keep_no_text(self) -> None:
        def with_tag(plain: bytes, tag: int, kind: int, amount: int, value: bytes) -> bytes:
            offset = struct.unpack_from("<I", plain, 4)[0]
            count = struct.unpack_from("<H", plain, offset)[0]
            entries = [plain[start:start + 12] for start in range(offset + 2, offset + 2 + count * 12, 12)]
            entries = [entry for entry in entries if struct.unpack_from("<H", entry)[0] != tag]
            inline = value if len(value) == 4 else struct.pack("<I", len(plain))
            entries.append(struct.pack("<HHI", tag, kind, amount) + inline)
            data = plain[:4] + struct.pack("<I", len(plain) + len(value)) + plain[8:] + value
            return data + struct.pack("<H", len(entries)) + b"".join(sorted(entries, key=lambda e: e[:2][::-1])) + b"\x00" * 4

        plain = encode(picture(), "TIFF")
        text = SECRET + b"\x00"
        table = SECRET.ljust(1536, b"\x00")
        # 남기지 않아도 그림이 열리는 태그는 버린다.
        for tag, kind, amount, value in (
            (301, 2, len(text), text), (282, 2, len(text), text), (318, 2, len(text), text),
            (532, 5, 12, SECRET.ljust(96, b"\x00")), (34675, 2, len(text), text), (320, 3, 768, table),
        ):
            with self.subTest(tag=tag):
                data = with_tag(plain, tag, kind, amount, value)
                self.assertIn(SECRET, data)
                cleaned = strip_metadata(data, "image/tiff")
                self.assertNotIn(SECRET, cleaned)
                self.assertEqual(
                    Image.open(io.BytesIO(cleaned)).tobytes(), Image.open(io.BytesIO(plain)).tobytes()
                )
                # 그림 데이터가 버린 값까지 덮으면 거부한다.
                offset = struct.unpack_from("<I", data, 4)[0]
                for start in range(offset + 2, len(data) - 4, 12):
                    if struct.unpack_from("<H", data, start)[0] == 279:
                        data = data[:start + 8] + struct.pack("<I", offset - 8) + data[start + 12:]
                with self.assertRaisesRegex(InvalidImageError, "overlaps"):
                    strip_metadata(data, "image/tiff")
        profile = struct.pack(">I", 128) + b"\x00" * 32 + b"acsp" + b"\x00" * 88
        data = with_tag(plain, 34675, 7, len(profile + SECRET), profile + SECRET)
        self.assertNotIn(SECRET, strip_metadata(data, "image/tiff"))
        offset = struct.unpack_from("<I", data, 4)[0]
        starts = {struct.unpack_from("<H", data, at)[0]: at for at in range(offset + 2, len(data) - 4, 12)}
        data = bytearray(data)
        struct.pack_into("<I", data, starts[273] + 8, offset - len(SECRET))
        struct.pack_into("<I", data, starts[279] + 8, len(SECRET))
        with self.assertRaisesRegex(InvalidImageError, "overlaps"):
            strip_metadata(bytes(data), "image/tiff")
        # 그림을 푸는 데 필요한 태그면 파일을 거부한다.
        for tag, kind, amount, value in (
            (262, 2, len(text), text), (258, 3, 8, SECRET.ljust(16, b"\x00")), (339, 2, len(text), text),
            (317, 3, 8, SECRET.ljust(16, b"\x00")),
        ):
            with self.subTest(tag=tag), self.assertRaises(InvalidImageError):
                strip_metadata(with_tag(plain, tag, kind, amount, value), "image/tiff")
        # 2바이트 값 뒤에 남는 자리.
        self.assertNotIn(b"\x01\x00XY", strip_metadata(with_tag(plain, 284, 3, 1, b"\x01\x00XY"), "image/tiff"))
        # 색상표를 쓰는 그림은 그대로 열린다.
        palette = encode(picture().convert("P"), "TIFF")
        before, after = Image.open(io.BytesIO(palette)), Image.open(io.BytesIO(strip_metadata(palette, "image/tiff")))
        self.assertEqual((after.mode, after.convert("RGB").tobytes()), ("P", before.convert("RGB").tobytes()))
        with self.assertRaisesRegex(InvalidImageError, "colour map"):
            strip_metadata(with_tag(palette, 320, 3, 776, SECRET.ljust(1552, b"\x00")), "image/tiff")

    def test_tiff_whose_picture_range_covers_private_data_is_rejected(self) -> None:
        for name, exif in {"description": Image.Exif(), "gps": private_exif()}.items():
            exif[270] = SECRET.decode()
            plain = encode(picture(), "TIFF", exif=exif)
            offset = struct.unpack_from("<I", plain, 4)[0]
            entries = {
                struct.unpack_from("<H", plain, start)[0]: start
                for start in range(offset + 2, offset + 2 + struct.unpack_from("<H", plain, offset)[0] * 12, 12)
            }
            self.assertNotIn(SECRET, strip_metadata(plain, "image/tiff"))
            # 그림을 파일 처음으로 옮겨 뒤의 정보를 덮게 하거나, 파일 끝을 넘게 한다.
            for start, size in ((8, len(plain) - 8), (8, len(plain) * 2)):
                data = bytearray(plain)
                struct.pack_into("<HHII", data, entries[273], 273, 4, 1, start)
                struct.pack_into("<HHII", data, entries[279], 279, 4, 1, size)
                with self.subTest(name, size=size), self.assertRaises(InvalidImageError):
                    strip_metadata(bytes(data), "image/tiff")
            # 남기는 태그의 값이 버리는 태그의 값을 가리켜도 같다. 가리키는 곳만 다른 파일은 받는다.
            count = struct.unpack_from("<H", plain, offset)[0]
            directory = plain[offset + 2:offset + 2 + count * 12]
            private = struct.unpack_from("<I", plain, entries[270] + 8)[0]
            for value, accepted in ((private, False), (len(plain), True)):
                data = bytearray(plain) + b"\x01" * 40
                struct.pack_into("<I", data, 4, len(data))
                data += struct.pack("<H", count + 1) + directory + struct.pack("<HHII", 318, 5, 2, value) + b"\x00" * 4
                with self.subTest(name, accepted=accepted):
                    if accepted:
                        self.assertNotIn(SECRET, strip_metadata(bytes(data), "image/tiff"))
                    else:
                        with self.assertRaises(InvalidImageError):
                            strip_metadata(bytes(data), "image/tiff")

    def test_tiff_with_inflated_tag_counts_uses_little_memory(self) -> None:
        plain = encode(picture(), "TIFF") + bytes(4_000_000)
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = plain[offset + 2:offset + 2 + count * 12]

        def tiff(*tags: int) -> bytes:
            added = b"".join(struct.pack("<HHII", tag, 3, 1_900_000, 8) for tag in tags)
            data = bytearray(plain)
            struct.pack_into("<I", data, 4, len(data))
            return bytes(data) + struct.pack("<H", count + len(tags)) + entries + added + b"\x00" * 4

        tracemalloc.start()
        try:
            # 버리는 값이 그림을 덮으므로 거부한다.
            with self.assertRaisesRegex(InvalidImageError, "overlaps"):
                strip_metadata(tiff(318, 319, 320, 532), "image/tiff")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 40_000_000)
        with self.assertRaises(InvalidImageError):
            strip_metadata(tiff(324, 325), "image/tiff")

    def test_large_pieces_shared_many_times_are_copied_once(self) -> None:
        amount, size = 60_000, 4_000_000
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = b"".join(
            plain[start:start + 12]
            for start in range(offset + 2, offset + 2 + count * 12, 12)
            if struct.unpack_from("<H", plain, start)[0] not in {273, 279}
        )
        table = len(plain) + size
        entries += struct.pack("<HHII", 273, 4, amount, table) + struct.pack("<HHII", 279, 4, amount, table + amount * 4)
        tiff = bytearray(plain) + b"\x07" * size + struct.pack("<I", len(plain)) * amount + struct.pack("<I", size) * amount
        struct.pack_into("<I", tiff, 4, len(tiff))
        tiff += struct.pack("<H", len(entries) // 12) + entries + b"\x00" * 4

        data = heic(heic(0, copies=amount, derived=(b"hvc1",)).index(b"PICTURE"), copies=amount, derived=(b"hvc1",))
        at = data.index(b"PICTURE")
        piece = struct.pack(">II", at, 1)
        self.assertEqual(data.count(piece), amount)
        data = data.replace(piece, struct.pack(">II", at + 7 + len(SECRET) * 3, size))
        data = data[:at - 8] + box(b"mdat", data[at:] + b"\x07" * size)
        # 여러 페이지가 같은 색 프로필을 가리키는 TIFF.
        profile = struct.pack(">I", size + 128) + b"\x00" * 32 + b"acsp" + b"\x00" * 88 + b"\x07" * size
        pages = bytearray(plain) + profile
        struct.pack_into("<I", pages, 4, len(pages))
        page = plain[offset + 2:offset + 2 + count * 12] + struct.pack("<HHII", 34675, 7, len(profile), len(plain))
        for _ in range(30_000):
            following = len(pages) + 2 + len(page) + 4
            pages += struct.pack("<H", count + 1) + page + struct.pack("<I", following)
        pages[-4:] = b"\x00" * 4
        for content_type, value in (("image/tiff", bytes(tiff)), ("image/tiff", bytes(pages)), ("image/heic", data)):
            began = time.process_time()
            cleaned = strip_metadata(value, content_type)
            with self.subTest(content_type):
                self.assertLess(time.process_time() - began, 3)
                self.assertIn(b"\x07" * size, cleaned)

    def test_heic_repeated_items_and_file_types_are_rejected(self) -> None:
        plain = heic(heic(0).index(b"PICTURE"))
        # EXIF 항목이 그림과 같은 번호를 쓰면 EXIF 도 그림으로 보인다.
        exif = plain.index(b"Exif" + SECRET) - 4
        self.assertEqual(plain[exif:exif + 2], b"\x00\x02")
        same = plain[:exif] + b"\x00\x01" + plain[exif + 2:]
        with self.assertRaisesRegex(InvalidImageError, "Repeated HEIC item"):
            strip_metadata(same, "image/heic")
        # 데이터 위치 표에서만 번호가 되풀이된 경우.
        entry = struct.pack(">HHHII", 2, 0, 1, plain.index(b"PICTURE") + 7, len(SECRET))
        self.assertEqual(plain.count(entry), 1)
        with self.assertRaisesRegex(InvalidImageError, "Repeated HEIC item location"):
            strip_metadata(plain.replace(entry, b"\x00\x01" + entry[2:]), "image/heic")
        with self.assertRaises(InvalidImageError):
            strip_metadata(plain + box(b"ftyp", b"heic\x00\x00\x00\x00" + SECRET), "image/heic")

        def typed(payload: bytes) -> bytes:
            size = len(box(b"ftyp", payload))
            return box(b"ftyp", payload) + heic(size + heic(0).index(b"PICTURE") - 16)[16:]

        cleaned = strip_metadata(typed(b"heicSECRmif1SECRMiHE"), "image/heic")
        self.assertEqual(cleaned[:28], box(b"ftyp", b"heic\x00\x00\x00\x00mif1heicMiHE"))
        for payload in (b"heic", b"heic\x00\x00\x00\x00mi", b"SECR\x00\x00\x00\x00heic"):
            with self.subTest(payload), self.assertRaisesRegex(InvalidImageError, "file type"):
                strip_metadata(typed(payload), "image/heic")
        many = typed(b"heic\x00\x00\x00\x00" + b"mif1" * 1_000_000)
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(InvalidImageError, "file type"):
                strip_metadata(many, "image/heic")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, len(many) * 3)

    def test_heic_properties_and_derived_items_keep_no_free_text(self) -> None:
        def with_property(name: bytes, payload: bytes) -> bytes:
            """udes 속성 자리에 같은 크기의 다른 속성을 넣는다."""
            plain = heic(0)
            space = len(box(b"udes", SECRET))
            size = len(box(name, payload)) - space
            data = heic(plain.index(b"PICTURE") + size)
            at = data.index(box(b"udes", SECRET))
            data = data[:at] + box(name, payload) + data[at + space:]
            for outer in (b"meta", b"iprp", b"ipco"):
                start = data.index(outer) - 4
                length = struct.unpack_from(">I", data, start)[0] + size
                data = data[:start] + struct.pack(">I", length) + data[start + 4:]
            return data

        alpha = b"\x00" * 4 + b"urn:mpeg:hevc:2015:auxid:1\x00"
        information = bytes.fromhex("0000000c000000084e01a5040001fe40")
        cleaned = strip_metadata(with_property(b"auxC", alpha + information), "image/heic")
        self.assertIn(alpha + information, cleaned)
        for payload, expected in (
            (alpha + information + SECRET, alpha + information + bytes(len(SECRET))),
            (alpha + SECRET, alpha + bytes(len(SECRET))),
            (b"\x00" * 4 + b"urn:maker:" + SECRET + b"\x00", bytes(15 + len(SECRET))),
            (b"\x00" * 4 + SECRET, bytes(4 + len(SECRET))),
        ):
            with self.subTest(payload):
                data = with_property(b"auxC", payload)
                cleaned = strip_metadata(data, "image/heic")
                self.assertEqual(len(cleaned), len(data))
                self.assertNotIn(SECRET, cleaned)
                self.assertIn(box(b"auxC", expected), cleaned)
        for name in (b"cclv", b"lhvC", b"oinf", b"tols"):
            with self.subTest(name):
                self.assertNotIn(SECRET, strip_metadata(with_property(name, SECRET), "image/heic"))
        with self.assertRaisesRegex(InvalidImageError, "channel count"):
            strip_metadata(with_property(b"pixi", b"\x00" * 4 + bytes((len(SECRET),)) + SECRET), "image/heic")

        # 해독 설정에서 부가 메시지(SEI, 39·40)만 빠지고, 정리한 파일을 다시 올려도 같다.
        def unit(kind: int, body: bytes) -> bytes:
            return bytes((kind,)) + struct.pack(">HH", 1, len(body)) + body

        settings, needed = b"\x01" + bytes(21), unit(32, b"ab") + unit(33, b"cd")
        messages = unit(39, SECRET) + unit(0x80 | 40, SECRET)
        cleaned = strip_metadata(with_property(b"hvcC", settings + b"\x04" + messages + needed), "image/heic")
        self.assertNotIn(SECRET, cleaned)
        self.assertIn(box(b"hvcC", settings + b"\x02" + needed + bytes(len(messages))), cleaned)
        self.assertEqual(strip_metadata(cleaned, "image/heic"), cleaned)

        # 1바이트씩 나뉜 구간의 수가 항목의 크기가 된다.
        links = box(b"iref", b"\x00" * 4 + box(b"dimg", struct.pack(">HHH", 4, 1, 1)))
        for kind, size in ((b"grid", 8), (b"iovl", 18), (b"tmap", 142), (b"iden", 0)):
            for copies in (size, size + 1):
                options = {"copies": copies, "derived": (kind,), "primary": 4}
                data = heic(heic(0, links, **options).index(b"PICTURE"), links, **options)
                with self.subTest(kind=kind, copies=copies):
                    if copies == size:
                        self.assertIn(b"PICTURE", strip_metadata(data, "image/heic"))
                    else:
                        with self.assertRaisesRegex(InvalidImageError, "derived item size"):
                            strip_metadata(data, "image/heic")

    def test_png_animation_with_many_large_frames_is_rejected(self) -> None:
        def chunk(kind: bytes, payload: bytes) -> bytes:
            return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", zlib.crc32(kind + payload))

        side = 5_000
        pixels = zlib.compress(bytes((side * 4 + 1) * side))
        header = chunk(b"IHDR", struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0))

        def animation(frames: int) -> bytes:
            body, number = chunk(b"IDAT", pixels), 0
            for _ in range(frames):
                body += chunk(b"fcTL", struct.pack(">IIIIIHHBB", number, side, side, 0, 0, 1, 10, 0, 0))
                body += chunk(b"fdAT", struct.pack(">I", number + 1) + pixels)
                number += 2
            return b"\x89PNG\r\n\x1a\n" + header + chunk(b"acTL", struct.pack(">II", frames, 0)) + body + chunk(b"IEND", b"")

        self.assertTrue(strip_metadata(animation(2), "image/png"))
        began = time.process_time()
        with self.assertRaisesRegex(InvalidImageError, "too large"):
            strip_metadata(animation(60), "image/png")
        self.assertLess(time.process_time() - began, 1)

    def test_overlapping_tiff_directories_are_rejected(self) -> None:
        plain = encode(picture(), "TIFF")
        offset = struct.unpack_from("<I", plain, 4)[0]
        count = struct.unpack_from("<H", plain, offset)[0]
        entries = plain[offset + 2:offset + 2 + count * 12]
        amount = 1_000
        # 12바이트씩 밀린 디렉터리가 뒤의 같은 태그 영역을 함께 쓴다. 태그 하나의 자리에 개수와 다음 위치를 겹쳐 적는다.
        unknown = struct.pack("<HHII", 65_000, 4, 1, 0)

        # 페이지로 이어진 경우: 각 디렉터리의 끝에 다음 디렉터리의 위치를 적는다.
        pages = bytearray(plain)
        pages += b"\x00" * (len(pages) % 2)
        base = len(pages)
        size = 60_000 - amount
        pages += bytes(12 * (amount + 61_000))
        for index in range(amount):
            start = base + index * 12
            struct.pack_into("<H", pages, start, size)
            following = start + 12 if index < amount - 1 else 0
            struct.pack_into("<I", pages, start + 2 + size * 12, following)
        pages[base + 2 + amount * 12:base + 2 + amount * 12 + len(entries)] = entries
        struct.pack_into("<I", pages, 4, base)

        # 버리는 하위 디렉터리로 가리킨 경우.
        base = len(plain)
        children = plain + (struct.pack("<H", 60_000) + b"\x00" * 10) * amount + unknown * 61_000
        table = len(children)
        children += struct.pack(f"<{amount}I", *(base + index * 12 for index in range(amount)))
        directory = len(children)
        children += struct.pack("<H", count + 1) + entries + struct.pack("<HHII", 34665, 4, amount, table) + b"\x00" * 4
        children = children[:4] + struct.pack("<I", directory) + children[8:]
        for name, data in (("pages", bytes(pages)), ("children", children)):
            began = time.process_time()
            with self.subTest(name):
                with self.assertRaisesRegex(InvalidImageError, "TIFF director"):
                    strip_metadata(data, "image/tiff")
                self.assertLess(time.process_time() - began, 3)

        # 값이 하나뿐인 태그의 개수를 부풀리면 페이지마다 큰 표를 다시 읽게 된다.
        wide = struct.pack("<HHII", 259, 3, 100_000, 8)
        listed = b"".join(
            wide if struct.unpack_from("<H", entries, at)[0] == 259 else entries[at:at + 12]
            for at in range(0, len(entries), 12)
        )
        self.assertIn(wide, listed)
        data = plain + b"\x01\x00" * 100_000
        data = data[:4] + struct.pack("<I", len(data)) + data[8:] + struct.pack("<H", count) + listed + b"\x00" * 4
        with self.assertRaisesRegex(InvalidImageError, "Invalid TIFF image tag"):
            strip_metadata(data, "image/tiff")

    def test_tiff_pages_sharing_a_large_piece_table_are_rejected(self) -> None:
        pieces = 50_000

        def tiff(pages: int) -> bytes:
            tables = 8 + 16
            data = b"II*\x00" + struct.pack("<I", tables + pieces * 8) + bytes(16)
            data += struct.pack("<I", 8) * pieces + struct.pack("<I", 1) * pieces
            for page in range(pages):
                entries = ((273, 4, pieces, tables), (279, 4, pieces, tables + pieces * 4))
                following = len(data) + 2 + len(entries) * 12 + 4 if page < pages - 1 else 0
                data += struct.pack("<H", len(entries)) + b"".join(struct.pack("<HHII", *entry) for entry in entries)
                data += struct.pack("<I", following)
            return data

        strip_metadata(tiff(2), "image/tiff")
        tracemalloc.start()
        try:
            with self.assertRaises(InvalidImageError):
                strip_metadata(tiff(40), "image/tiff")
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 60_000_000)

    def test_tiff_with_embedded_jpeg_streams_is_rejected(self) -> None:
        with self.assertRaises(InvalidImageError):
            strip_metadata(encode(picture(), "TIFF", compression="jpeg"), "image/tiff")

    @unittest.skipUnless(shutil.which("sips"), "sips is macOS only")
    def test_heic_blanks_exif_and_stays_decodable(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "a.jpg").write_bytes(encode(picture((640, 480)), "JPEG", exif=private_exif()))

            def convert(kind: str, source: str, target: str) -> bytes:
                subprocess.run(
                    ["sips", "-s", "format", kind, str(root / source), "--out", str(root / target)],
                    check=True, capture_output=True,
                )
                return (root / target).read_bytes()

            before = convert("heic", "a.jpg", "a.heic")
            self.assertIn(SECRET, before)
            after = strip_metadata(before, "image/heic")
            self.assertNotIn(SECRET, after)
            (root / "b.heic").write_bytes(after)
            self.assertEqual(
                frames(convert("png", "a.heic", "a.png")), frames(convert("png", "b.heic", "b.png"))
            )

    def test_heic_keeps_only_known_picture_items(self) -> None:
        before = heic(heic(0).index(b"PICTURE"))
        after = strip_metadata(before, "image/heic")
        self.assertEqual(len(after), len(before))
        self.assertNotIn(SECRET, after)
        self.assertIn(b"PICTURE", after)
        self.assertIn(box(b"irot", b"\x01"), after)
        # 대표 그림이 모르는 종류이거나 없으면 빈 사진이 되므로 거부한다.
        for primary in (3, 9):
            with self.subTest(primary=primary), self.assertRaisesRegex(InvalidImageError, "picture data"):
                strip_metadata(heic(before.index(b"PICTURE"), primary=primary), "image/heic")
        # 이어 붙일 조각이 모르는 종류여도 같다.
        for source, accepted in ((1, True), (3, False)):
            tiles = box(b"iref", b"\x00" * 4 + box(b"dimg", struct.pack(">HHH", 1, 1, source)))
            data = heic(heic(0, tiles).index(b"PICTURE"), tiles)
            with self.subTest(source=source):
                if accepted:
                    self.assertIn(tiles, strip_metadata(data, "image/heic"))
                else:
                    with self.assertRaisesRegex(InvalidImageError, "picture data"):
                        strip_metadata(data, "image/heic")
        # 데이터가 없는 iden 이 대표이면, 실제 그림까지 이어지는 참조가 있어야 한다.
        for sources, accepted in (
            ({}, False), ({4: ()}, False), ({4: (1,)}, True), ({4: (4,)}, False),
            ({4: (5,), 5: (1,)}, True), ({4: (5,), 5: (4,)}, False), ({4: (5,)}, False),
        ):
            links = box(b"iref", b"\x00" * 4 + b"".join(
                box(b"dimg", struct.pack(f">HH{len(items)}H", number, len(items), *items))
                for number, items in sources.items()
            )) if sources else b""
            options = {"primary": 4, "derived": (b"iden", b"iden")}
            data = heic(heic(0, links, **options).index(b"PICTURE"), links, **options)
            with self.subTest(sources=sources):
                if accepted:
                    self.assertIn(b"PICTURE", strip_metadata(data, "image/heic"))
                else:
                    with self.assertRaisesRegex(InvalidImageError, "picture data"):
                        strip_metadata(data, "image/heic")
        with self.assertRaisesRegex(InvalidImageError, "location table"):
            strip_metadata(heic(before.index(b"PICTURE"), sizes=b"\x11\x00"), "image/heic")
        # 구간 수는 파일 전체로 제한한다.
        with patch("upload_service.metadata_strip._MAX_PIECES", 50):
            for copies, accepted in ((40, True), (60, False)):
                data = heic(heic(0, copies=copies).index(b"PICTURE"), copies=copies)
                data = data.replace(struct.pack(">II", data.index(b"PICTURE"), 1), struct.pack(">II", len(data) - 1, 1))
                with self.subTest(copies=copies):
                    if accepted:
                        strip_metadata(data, "image/heic")
                    else:
                        with self.assertRaisesRegex(InvalidImageError, "Too many"):
                            strip_metadata(data, "image/heic")
        # 그림 길이를 늘려 촬영 정보를 덮으면 그 내용이 그림으로 남으므로 거부한다.
        for size in (8, 7 + len(SECRET)):
            with self.subTest(size=size), self.assertRaises(InvalidImageError):
                strip_metadata(heic(before.index(b"PICTURE"), picture_size=size), "image/heic")
        # 제조사 전용 상자는 비우고, 동영상은 거부한다.
        vendor = strip_metadata(before + box(b"xvnd", SECRET), "image/heic")
        self.assertEqual(vendor, after + box(b"free", b"\x00" * len(SECRET)))
        for repeated in (box(b"idat", SECRET) * 2, box(b"hdlr", b"\x00" * 24 + SECRET)):
            offset = heic(0, repeated).index(b"PICTURE")
            with self.assertRaises(InvalidImageError):
                strip_metadata(heic(offset, repeated), "image/heic")
        # 데이터가 파일 안에 있다는 표시만 받는다. 외부 주소가 있으면 거부한다.
        for reference, accepted in ((b"\x00\x00\x00\x01", True), (b"\x00" * 4 + SECRET, False)):
            links = box(b"dinf", box(b"dref", b"\x00" * 7 + b"\x01" + box(b"url ", reference)))
            data = heic(heic(0, links).index(b"PICTURE"), links)
            with self.subTest(reference=reference):
                if accepted:
                    self.assertIn(links, strip_metadata(data, "image/heic"))
                else:
                    with self.assertRaisesRegex(InvalidImageError, "data reference"):
                        strip_metadata(data, "image/heic")
        # 그림 사이의 관계는 아는 종류의 항목 번호만 남긴다.
        group = struct.pack(">IIII", 0, 9, 1, 1)
        for name, links, kept in (
            ("reference", box(b"iref", b"\x00" * 4 + box(b"cdsc", struct.pack(">HHH", 2, 1, 1)) + box(b"xprv", SECRET)), b"cdsc"),
            ("group", box(b"grpl", box(b"altr", group) + box(b"xprv", SECRET)), b"altr"),
            ("long reference", box(b"iref", b"\x00" * 4 + box(b"cdsc", struct.pack(">HHH", 2, 1, 1) + SECRET)), None),
            ("long group", box(b"grpl", box(b"altr", group + SECRET)), None),
        ):
            data = heic(heic(0, links).index(b"PICTURE"), links)
            with self.subTest(name):
                if kept:
                    cleaned = strip_metadata(data, "image/heic")
                    self.assertNotIn(SECRET, cleaned)
                    self.assertIn(kept, cleaned)
                    self.assertEqual(len(cleaned), len(data))
                    # 빈 상자는 표 안이 아니라 표 바로 뒤에 온다.
                    unknown = box(b"xprv", SECRET)
                    table = struct.pack(">I", len(links) - len(unknown)) + links[4:].replace(unknown, b"")
                    self.assertIn(table + box(b"free", b"\x00" * len(SECRET)), cleaned)
                else:
                    with self.assertRaisesRegex(InvalidImageError, "item reference"):
                        strip_metadata(data, "image/heic")
        # 참조가 아주 많아도 이어 붙이는 시간이 제곱으로 늘지 않는다.
        links = box(b"iref", b"\x00" * 4 + box(b"cdsc", struct.pack(">HHH", 2, 1, 1)) * 1_000_000)
        many = heic(heic(0, links).index(b"PICTURE"), links)
        began = time.process_time()
        self.assertIn(links, strip_metadata(many, "image/heic"))
        self.assertLess(time.process_time() - began, 20)
        # 처리기의 예약 칸에 적힌 내용도 지운다.
        reserved = heic(heic(0).index(b"PICTURE")).replace(b"pict" + b"\x00" * 12, b"pict" + SECRET[:12])
        self.assertNotIn(SECRET[:12], strip_metadata(reserved, "image/heic"))
        # 그림 상자와 구간이 모두 많아도 상자를 구간마다 다시 훑지 않는다.
        amount = 20_000
        empty = box(b"mdat", b"") * amount
        options = {"copies": amount, "derived": (b"hvc1",)}
        many = heic(heic(0, **options).index(b"PICTURE") + len(empty), **options)
        at = many.index(b"PICTURE") - 8
        began = time.process_time()
        self.assertIn(b"PICTURE", strip_metadata(many[:at] + empty + many[at:], "image/heic"))
        self.assertLess(time.process_time() - began, 5)
        single = box(b"idat", SECRET)
        self.assertNotIn(SECRET, strip_metadata(heic(heic(0, single).index(b"PICTURE"), single), "image/heic"))
        # 그림이 비운 상자를 가리키면 지운 내용이 되살아나므로 거부한다.
        outside = heic(len(before) + 8) + box(b"xvnd", SECRET * 4)
        for broken in (before + box(b"moov", SECRET), outside):
            with self.assertRaises(InvalidImageError):
                strip_metadata(broken, "image/heic")

    def test_data_after_fixed_size_blocks_is_rejected(self) -> None:
        def longer(data: bytes, kind: bytes) -> bytes:
            """상자 뒤에 정보를 붙이고, 그 상자를 감싸는 상자의 크기도 맞춘다."""
            changed = bytearray(data)
            start = data.index(kind) - 4
            end = start + struct.unpack_from(">I", data, start)[0]
            for name in {b"meta", b"iprp", b"ipco", kind}:
                outer = data.find(name) - 4
                size = struct.unpack_from(">I", data, outer)[0] if outer >= 0 else 0
                if outer <= start and end <= outer + size:
                    struct.pack_into(">I", changed, outer, size + len(SECRET))
            changed[end:end] = SECRET
            return bytes(changed)

        picture_at = heic(0).index(b"PICTURE")
        strip_metadata(heic(picture_at), "image/heic")
        for kind in (b"pitm", b"iloc", b"ipma", b"irot"):
            with self.subTest(kind=kind), self.assertRaisesRegex(InvalidImageError, "Invalid HEIC"):
                strip_metadata(longer(heic(picture_at + len(SECRET)), kind), "image/heic")

        # 속성 개수 앞에서 잘린 표는 상자 끝과 길이가 맞아도 거부한다.
        table = box(b"ipma", b"\x00" * 8)
        cut = heic(picture_at + 2).replace(table, box(b"ipma", struct.pack(">IIH", 0, 1, 1)))
        for name in (b"meta", b"iprp"):
            at = cut.index(name) - 4
            cut = cut[:at] + struct.pack(">I", struct.unpack_from(">I", cut, at)[0] + 2) + cut[at + 4:]
        with self.assertRaisesRegex(InvalidImageError, "Truncated HEIC property table"):
            strip_metadata(cut, "image/heic")

        body = struct.pack(">IIB", 2835, 2835, 1) + SECRET
        chunk = struct.pack(">I", len(body)) + b"pHYs" + body + struct.pack(">I", zlib.crc32(b"pHYs" + body))
        png = encode(picture(), "PNG")
        with self.assertRaisesRegex(InvalidImageError, "PNG chunk size"):
            strip_metadata(png[:33] + chunk + png[33:], "image/png")

        webp = encode(picture(mode="RGBA"), "WEBP", lossless=True, exif=private_exif())
        self.assertEqual(webp[12:16], b"VP8X")
        extra = SECRET + b"\x00" * (len(SECRET) & 1)
        webp = (
            b"RIFF" + struct.pack("<I", len(webp) - 8 + len(extra)) + b"WEBPVP8X" + struct.pack("<I", 10 + len(extra))
            + webp[20:30] + extra + webp[30:]
        )
        with self.assertRaisesRegex(InvalidImageError, "WebP chunk size"):
            strip_metadata(webp, "image/webp")

    def test_heic_tables_cut_short_are_rejected_without_other_errors(self) -> None:
        # 파일만 자르면 바깥 상자 크기에서 먼저 걸리므로, meta 크기를 맞춰 표 안쪽이 잘린 경우를 만든다.
        data = heic(heic(0).index(b"PICTURE"))
        start = data.index(b"meta") - 4
        end = data.index(b"mdat") - 4
        for cut in range(start + 8, end):
            with self.subTest(cut=cut), self.assertRaises(InvalidImageError):
                strip_metadata(
                    data[:start] + struct.pack(">I", cut - start) + data[start + 4:cut] + data[end:], "image/heic"
                )

    def test_gif_without_a_trailer_is_still_accepted(self) -> None:
        gif = encode(picture().convert("P"), "GIF")
        self.assertEqual(strip_metadata(gif[:-1], "image/gif"), strip_metadata(gif, "image/gif"))

    def test_truncated_files_are_rejected_without_other_errors(self) -> None:
        samples = {
            "image/png": encode(picture(), "PNG"),
            "image/webp": encode(picture(), "WEBP", exif=private_exif()),
            "image/gif": encode(picture().convert("P"), "GIF"),
            "image/tiff": encode(picture(), "TIFF", exif=private_exif()),
            "image/heic": heic(heic(0).index(b"PICTURE")),
        }
        for content_type, data in samples.items():
            for size in range(0, len(data) - 1, max(1, len(data) // 200)):
                with self.subTest(content_type=content_type, size=size):
                    try:
                        strip_metadata(data[:size], content_type)
                    except InvalidImageError:
                        continue
                    self.fail("truncated file was accepted")


class UploadMetadataTests(unittest.TestCase):
    def upload(self, content: bytes) -> tuple[int, dict, list[bytes]]:
        with tempfile.TemporaryDirectory() as directory:
            settings = make_settings(Path(directory), require_storage_mount=False)
            app = UploadApplication(settings)
            app.db = Mock()
            app.db.insert_asset.return_value = 1
            boundary = b"test-boundary"
            body = (
                b"--" + boundary + b'\r\nContent-Disposition: form-data; name="image"; filename="a.jpg"\r\n'
                b"Content-Type: image/jpeg\r\n\r\n" + content + b"\r\n--" + boundary + b"--\r\n"
            )
            handler = SimpleNamespace(
                headers={
                    "Content-Type": "multipart/form-data; boundary=test-boundary",
                    "Content-Length": str(len(body)),
                },
                rfile=io.BytesIO(body),
            )
            status, payload = app.handle_upload(SimpleNamespace(handler=handler))
            files = [path.read_bytes() for path in settings.original_root.rglob("*") if path.is_file()]
            return status, payload, files

    @unittest.skipUnless(shutil.which("sips"), "sips is macOS only")
    def test_stored_original_has_no_location(self) -> None:
        status, payload, files = self.upload(encode(picture(), "JPEG", exif=private_exif(6)))
        self.assertEqual(status, HTTPStatus.CREATED)
        self.assertEqual(len(files), 1)
        self.assertNotIn(SECRET, files[0])
        self.assertEqual(payload["original"]["bytes"], len(files[0]))
        self.assertEqual(payload["sha256"], hashlib.sha256(files[0]).hexdigest())
        self.assertEqual((payload["original"]["width"], payload["original"]["height"]), (32, 48))

    @unittest.skipUnless(shutil.which("sips"), "sips is macOS only")
    def test_broken_exif_header_is_a_client_error(self) -> None:
        photo = encode(picture(), "WEBP", exif=private_exif(6))
        start = photo.index(b"EXIF") + 8
        start += 6 if photo[start:start + 6] == b"Exif\x00\x00" else 0
        status, _, files = self.upload(photo[:start] + b"XX" + photo[start + 2:])
        self.assertEqual((status, files), (HTTPStatus.BAD_REQUEST, []))

    def test_original_is_not_stored_when_metadata_cannot_be_removed(self) -> None:
        with patch.object(
            image_ops, "_run_pillow_worker", side_effect=InvalidImageError("broken structure")
        ):
            status, _, files = self.upload(encode(picture(), "JPEG", exif=private_exif()))
        self.assertEqual((status, files), (HTTPStatus.BAD_REQUEST, []))


if __name__ == "__main__":
    unittest.main()
