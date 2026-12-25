from __future__ import annotations

import json
import mimetypes
import struct
import subprocess
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path

from .errors import ImageProcessingTimeoutError, InvalidImageError
from .metadata_strip import strip_metadata


ALLOWED_CONTENT_TYPES = {
    # 원본 업로드로 허용할 MIME 타입과 내부 확장자 매핑이다.
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/heic": ".heic",
    "image/tiff": ".tiff",
}

THUMBNAIL_FORMATS = {
    # 현재 환경에서 썸네일 출력 시 사용할 수 있는 확장자 매핑이다.
    "jpeg": ".jpg",
    "png": ".png",
    "webp": ".webp",
}

ORIENTATION_CONTENT_TYPES = {
    # Pillow가 EXIF 방향을 읽고 썸네일에도 같은 보정을 적용할 수 있는 입력 형식이다.
    "image/jpeg",
    "image/png",
    "image/tiff",
    "image/webp",
}


@dataclass
class ImageInfo:
    """이미지에서 추출한 핵심 메타데이터."""

    content_type: str
    width: int
    height: int
    file_ext: str


def _run_image_command(
    command: list[str],
    timeout_seconds: int,
) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            command,
            check=True,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise ImageProcessingTimeoutError(
            f"Image command exceeded {timeout_seconds} seconds"
        ) from exc


def detect_content_type(path: Path, timeout_seconds: int = 30) -> str:
    # 확장자 대신 실제 파일 내용을 기준으로 MIME 타입을 판단한다.
    completed = _run_image_command(
        ["file", "--brief", "--mime-type", str(path)],
        timeout_seconds,
    )
    return completed.stdout.strip()


def thumbnail_extension(output_format: str) -> str:
    # 파일명 생성 시 포맷과 확장자가 일관되게 맞도록 분리해둔다.
    if output_format not in THUMBNAIL_FORMATS:
        raise ValueError(f"Unsupported thumbnail format: {output_format}")
    return THUMBNAIL_FORMATS[output_format]


def inspect_image(
    path: Path,
    timeout_seconds: int = 30,
    max_pixels: int = 40_000_000,
) -> ImageInfo:
    # sips로 픽셀 크기를 읽고, file 명령으로 MIME 타입을 검증한다.
    try:
        content_type = detect_content_type(path, timeout_seconds)
    except subprocess.CalledProcessError as exc:
        raise InvalidImageError("Unable to identify uploaded image") from exc
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise InvalidImageError(f"Unsupported content type: {content_type}")

    try:
        completed = _run_image_command(
            ["sips", "-g", "pixelWidth", "-g", "pixelHeight", str(path)],
            timeout_seconds,
        )
    except subprocess.CalledProcessError as exc:
        raise InvalidImageError("Unable to decode uploaded image") from exc
    width = None
    height = None
    try:
        for raw_line in completed.stdout.splitlines():
            # macOS sips 출력은 "pixelWidth: 123" 형태라서 직접 파싱한다.
            line = raw_line.strip()
            if line.startswith("pixelWidth:"):
                width = int(line.split(":", 1)[1].strip())
            elif line.startswith("pixelHeight:"):
                height = int(line.split(":", 1)[1].strip())
    except ValueError as exc:
        raise InvalidImageError("Invalid uploaded image dimensions") from exc
    if width is None or height is None or width <= 0 or height <= 0:
        raise InvalidImageError("Unable to inspect uploaded image dimensions")
    if content_type in ORIENTATION_CONTENT_TYPES:
        width, height = inspect_oriented_dimensions_with_pillow(
            path,
            timeout_seconds,
            max_pixels,
        )
    return ImageInfo(
        content_type=content_type,
        width=width,
        height=height,
        file_ext=ALLOWED_CONTENT_TYPES[content_type],
    )


def create_thumbnail(
    source: Path,
    destination: Path,
    width: int,
    output_format: str,
    timeout_seconds: int = 30,
    max_pixels: int = 40_000_000,
) -> ImageInfo:
    # 썸네일 대상 폴더는 미리 준비해두고, 포맷에 맞는 인코더로 리사이즈+변환을 한다.
    destination.parent.mkdir(parents=True, exist_ok=True)
    if output_format == "webp":
        return create_thumbnail_with_pillow(
            source,
            destination,
            width,
            output_format,
            timeout_seconds,
            max_pixels,
        )
    _run_image_command(
        [
            "sips",
            "-s",
            "format",
            output_format,
            "--resampleWidth",
            str(width),
            str(source),
            "--out",
            str(destination),
        ],
        timeout_seconds,
    )
    return inspect_image(destination, timeout_seconds, max_pixels)


def _run_pillow_worker(
    arguments: list[str],
    timeout_seconds: int,
    operation_name: str,
) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(
            [sys.executable, "-m", "upload_service.pillow_worker", *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise ImageProcessingTimeoutError(
            f"{operation_name} exceeded {timeout_seconds} seconds"
        ) from exc
    if completed.returncode == 2:
        detail = completed.stderr.strip() or "Unable to decode uploaded image"
        raise InvalidImageError(detail)
    if completed.returncode != 0:
        detail = completed.stderr.strip() or "unknown Pillow worker error"
        raise RuntimeError(f"{operation_name} failed: {detail}")
    return completed


def strip_image_metadata(
    path: Path,
    timeout_seconds: int = 30,
    max_pixels: int = 40_000_000,
) -> int:
    """올린 파일에서 촬영 위치 같은 부가 정보를 빼고 새 바이트 수를 돌려준다."""

    try:
        content_type = detect_content_type(path, timeout_seconds)
    except subprocess.CalledProcessError as exc:
        raise InvalidImageError("Unable to identify uploaded image") from exc
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise InvalidImageError(f"Unsupported content type: {content_type}")
    _run_pillow_worker(
        ["strip", str(path), content_type, str(max_pixels)],
        timeout_seconds,
        "Image metadata removal",
    )
    return path.stat().st_size


def strip_file_metadata(path: Path, content_type: str, max_pixels: int) -> None:
    """격리된 작업 프로세스 안에서 파일을 부가 정보가 없는 내용으로 바꾼다."""

    orientation = 1
    if content_type in ORIENTATION_CONTENT_TYPES:
        orientation = read_orientation_with_pillow(path, max_pixels)
    path.write_bytes(strip_metadata(path.read_bytes(), content_type, orientation))


def inspect_oriented_dimensions_with_pillow(
    source: Path,
    timeout_seconds: int,
    max_pixels: int,
) -> tuple[int, int]:
    completed = _run_pillow_worker(
        ["inspect", str(source), str(max_pixels)],
        timeout_seconds,
        "Pillow metadata inspection",
    )
    try:
        payload = json.loads(completed.stdout)
        width = int(payload["width"])
        height = int(payload["height"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise RuntimeError("Pillow metadata worker returned invalid output") from exc
    if width <= 0 or height <= 0:
        raise InvalidImageError("Unable to inspect uploaded image dimensions")
    return width, height


def create_thumbnail_with_pillow(
    source: Path,
    destination: Path,
    width: int,
    output_format: str,
    timeout_seconds: int = 30,
    max_pixels: int = 40_000_000,
) -> ImageInfo:
    # Pillow 디코딩도 외부 프로세스로 격리해 CPU 작업에 제한시간을 강제한다.
    _run_pillow_worker(
        [
            "render",
            str(source),
            str(destination),
            str(width),
            output_format,
            str(max_pixels),
        ],
        timeout_seconds,
        "Pillow thumbnail generation",
    )
    return inspect_image(destination, timeout_seconds, max_pixels)


def render_thumbnail_with_pillow(
    source: Path,
    destination: Path,
    width: int,
    output_format: str,
    max_pixels: int,
) -> None:
    """격리된 작업 프로세스 안에서 EXIF 방향을 반영해 썸네일을 생성한다."""

    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "WebP thumbnail generation requires Pillow. Install project dependencies first."
        ) from exc

    resized = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.width * image.height > max_pixels:
                    raise InvalidImageError(
                        f"Image exceeds max pixel count of {max_pixels}"
                    )
                # 입력 형식과 무관하게 EXIF 방향을 실제 픽셀에 반영한 뒤 메타데이터를 제거한다.
                oriented = ImageOps.exif_transpose(image)
                try:
                    has_transparency = oriented.mode in {"RGBA", "LA"} or (
                        "transparency" in oriented.info
                    )
                    working = oriented.convert("RGBA" if has_transparency else "RGB")
                    try:
                        target_height = max(
                            1,
                            round((working.height * width) / working.width),
                        )
                        resized = working.resize(
                            (width, target_height),
                            Image.Resampling.LANCZOS,
                        )
                    finally:
                        working.close()
                finally:
                    if oriented is not image:
                        oriented.close()
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise InvalidImageError("Image exceeds safe decoder pixel limits") from exc
    except (UnidentifiedImageError, OSError) as exc:
        raise InvalidImageError("Unable to decode uploaded image") from exc

    if resized is None:
        raise InvalidImageError("Unable to resize uploaded image")
    try:
        resized.save(
            destination,
            format=output_format.upper(),
            quality=85,
            method=6,
            lossless=False,
        )
    finally:
        resized.close()


def read_oriented_dimensions_with_pillow(
    source: Path,
    max_pixels: int,
) -> tuple[int, int]:
    """Pillow가 읽은 EXIF 방향을 반영해 화면 기준 크기를 반환한다."""

    width, height, orientation = _read_header_with_pillow(source, max_pixels)
    return (height, width) if orientation in {5, 6, 7, 8} else (width, height)


def read_orientation_with_pillow(source: Path, max_pixels: int) -> int:
    return _read_header_with_pillow(source, max_pixels)[2]


def _read_header_with_pillow(source: Path, max_pixels: int) -> tuple[int, int, int]:

    try:
        from PIL import Image, UnidentifiedImageError
    except ModuleNotFoundError as exc:
        raise RuntimeError(
            "Image metadata inspection requires Pillow. Install project dependencies first."
        ) from exc

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(source) as image:
                if image.width * image.height > max_pixels:
                    raise InvalidImageError(
                        f"Image exceeds max pixel count of {max_pixels}"
                    )
                orientation = image.getexif().get(274, 1)
                return image.width, image.height, orientation
    except (Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise InvalidImageError("Image exceeds safe decoder pixel limits") from exc
    except InvalidImageError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, struct.error) as exc:
        # 머리말이 깨진 EXIF 는 Pillow 가 SyntaxError 등으로 알린다.
        raise InvalidImageError("Unable to decode uploaded image") from exc


def guess_download_name(filename: str, fallback_ext: str) -> str:
    # 다운로드용 원본 이름은 사용자 이름을 최대한 살리되 확장자는 보정한다.
    basename = Path(filename.replace("\\", "/")).name.replace("\x00", "").strip()
    if not basename:
        basename = "upload" + fallback_ext
    guessed_type, guessed_encoding = mimetypes.guess_type(basename)
    if guessed_type and not guessed_encoding:
        download_name = basename
    else:
        stem = Path(basename).stem or "upload"
        download_name = stem + fallback_ext

    # 메타데이터와 psql 명령 인자가 비정상적으로 커지지 않도록 이름 길이를 제한한다.
    suffix = Path(download_name).suffix
    max_stem_length = max(1, 200 - len(suffix))
    return Path(download_name).stem[:max_stem_length] + suffix
