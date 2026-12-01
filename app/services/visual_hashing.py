"""Read-only perceptual image hashes and image-input safety checks."""
from __future__ import annotations

import math
import os
import stat
from pathlib import Path

import rawpy
from PIL import Image, ImageOps, UnidentifiedImageError

VISUAL_HASH_VERSION = 1
_HASH_SIZE = 8
_DCT_SIZE = 32
_RAW_EXTENSIONS = {
    '.3fr', '.arw', '.cr2', '.cr3', '.dcr', '.dng', '.erf', '.fff',
    '.iiq', '.kdc', '.mef', '.mos', '.mrw', '.nef', '.nrw', '.orf',
    '.pef', '.raf', '.raw', '.rw2', '.rwl', '.sr2', '.srf', '.x3f',
}
_PIL_FORMATS = {
    'BMP', 'DDS', 'GIF', 'ICO', 'JPEG', 'JPEG2000', 'PNG', 'PPM',
    'TGA', 'TIFF', 'WEBP',
}


class UnsupportedImageError(ValueError):
    """Raised when an image cannot be decoded by the installed libraries."""


class ImageChangedDuringAnalysisError(OSError):
    """Raised when file identity or metadata changes during analysis."""


def stat_signature(stat_result) -> tuple:
    return (
        stat_result.st_size,
        stat_result.st_mtime_ns,
        getattr(stat_result, 'st_ctime_ns', None) if os.name != 'nt' else None,
        getattr(stat_result, 'st_dev', None),
        getattr(stat_result, 'st_ino', None),
    )


def signature_token(stat_result) -> str:
    return ':'.join(str(value) for value in stat_signature(stat_result))


def hamming_distance(first: str, second: str) -> int:
    if (
        not isinstance(first, str)
        or not isinstance(second, str)
        or len(first) != 16
        or len(second) != 16
    ):
        raise ValueError('Los hashes visuales deben tener 64 bits en hexadecimal.')
    try:
        return (int(first, 16) ^ int(second, 16)).bit_count()
    except ValueError as exc:
        raise ValueError('El hash visual contiene caracteres no hexadecimales.') from exc


def _perceptual_hash(pixels: list) -> str:
    cosines = [
        [
            math.cos((2 * position + 1) * frequency * math.pi / (2 * _DCT_SIZE))
            for position in range(_DCT_SIZE)
        ]
        for frequency in range(_HASH_SIZE)
    ]
    row_coefficients = []
    for row in range(_DCT_SIZE):
        source_row = pixels[row * _DCT_SIZE:(row + 1) * _DCT_SIZE]
        row_coefficients.append([
            sum(source_row[x] * cosines[u][x] for x in range(_DCT_SIZE))
            for u in range(_HASH_SIZE)
        ])

    alpha = [math.sqrt(1 / _DCT_SIZE)] + [
        math.sqrt(2 / _DCT_SIZE)
    ] * (_HASH_SIZE - 1)
    coefficients = []
    for v in range(_HASH_SIZE):
        for u in range(_HASH_SIZE):
            value = sum(
                row_coefficients[y][u] * cosines[v][y]
                for y in range(_DCT_SIZE)
            ) * alpha[u] * alpha[v]
            coefficients.append(value)

    median_values = sorted(coefficients[1:])
    median = median_values[len(median_values) // 2]
    bits = 0
    for coefficient in coefficients:
        bits = (bits << 1) | int(coefficient > median)
    return '{:016x}'.format(bits)


def _difference_hash(pixels: list, width: int) -> str:
    bits = 0
    for row in range(_HASH_SIZE):
        offset = row * width
        for column in range(_HASH_SIZE):
            bits = (bits << 1) | int(pixels[offset + column] > pixels[offset + column + 1])
    return '{:016x}'.format(bits)


def _hash_image(image: Image.Image, max_pixels: int) -> tuple:
    width, height = image.size
    if width < 1 or height < 1 or width * height > max_pixels:
        raise ValueError(
            'Dimensiones de imagen fuera del límite de análisis ({:,} píxeles).'.format(
                max_pixels
            )
        )

    image = ImageOps.exif_transpose(image)
    grayscale = image.convert('L')
    phash_image = grayscale.resize(
        (_DCT_SIZE, _DCT_SIZE),
        Image.Resampling.LANCZOS
    )
    dhash_image = grayscale.resize(
        (_HASH_SIZE + 1, _HASH_SIZE),
        Image.Resampling.LANCZOS
    )
    return (
        _perceptual_hash([float(value) for value in phash_image.getdata()]),
        _difference_hash(list(dhash_image.getdata()), _HASH_SIZE + 1),
    )


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, 'is_junction', None)
    return path.is_symlink() or bool(is_junction and is_junction())


def _safe_resolved_path(root: Path, file_path: Path) -> Path:
    if not file_path.is_absolute():
        raise ValueError('La ruta del archivo no es absoluta.')
    normalized_root = os.path.normcase(os.path.normpath(str(root)))
    normalized_file = os.path.normcase(os.path.normpath(str(file_path)))
    try:
        if os.path.commonpath((normalized_root, normalized_file)) != normalized_root:
            raise ValueError('La ruta del archivo escapa de la raíz seleccionada.')
    except ValueError as exc:
        raise ValueError('La ruta del archivo escapa de la raíz seleccionada.') from exc

    relative = file_path.relative_to(root)
    current = root
    for part in relative.parts:
        current = current / part
        if _is_link_or_junction(current):
            raise ValueError('No se analizan enlaces simbólicos ni junctions.')

    resolved_root = root.resolve(strict=True)
    resolved_file = file_path.resolve(strict=True)
    try:
        if os.path.commonpath((
            os.path.normcase(os.path.normpath(str(resolved_root))),
            os.path.normcase(os.path.normpath(str(resolved_file))),
        )) != os.path.normcase(os.path.normpath(str(resolved_root))):
            raise ValueError('La ruta del archivo escapa de la raíz seleccionada.')
    except ValueError as exc:
        raise ValueError('La ruta del archivo escapa de la raíz seleccionada.') from exc
    if stat.S_ISLNK(file_path.lstat().st_mode) or not stat.S_ISREG(file_path.stat().st_mode):
        raise ValueError('La ruta seleccionada no es un archivo regular.')
    return resolved_file


def validate_image_path(root: Path, file_path: Path) -> Path:
    """Resolve a file only when it remains under the validated root."""
    return _safe_resolved_path(root, file_path)


def _hash_with_pillow(
    file_path: Path,
    max_pixels: int,
    root: Path
) -> tuple:
    with file_path.open('rb') as source:
        opened_stat = os.fstat(source.fileno())
        if stat_signature(opened_stat) != stat_signature(file_path.stat()):
            raise ImageChangedDuringAnalysisError(
                'El archivo fue sustituido al abrirlo para análisis.'
            )
        with Image.open(source) as image:
            if image.format not in _PIL_FORMATS:
                raise UnsupportedImageError(
                    'Formato de imagen no compatible: {}'.format(image.format)
                )
            hashes = _hash_image(image, max_pixels)
            image.load()
        final_descriptor_stat = os.fstat(source.fileno())

    resolved_after = _safe_resolved_path(root, file_path)
    path_stat = resolved_after.stat()
    if (
        stat_signature(opened_stat) != stat_signature(final_descriptor_stat)
        or stat_signature(final_descriptor_stat) != stat_signature(path_stat)
    ):
        raise ImageChangedDuringAnalysisError(
            'El archivo cambió durante el análisis visual.'
        )
    return hashes


def _hash_with_rawpy(file_path: Path, max_pixels: int, root: Path) -> tuple:
    before = file_path.stat()
    with rawpy.imread(str(file_path)) as raw_image:
        sizes = raw_image.sizes
        width = int(sizes.width)
        height = int(sizes.height)
        if width < 1 or height < 1 or width * height > max_pixels:
            raise ValueError(
                'Dimensiones RAW fuera del límite de análisis ({:,} píxeles).'.format(
                    max_pixels
                )
            )
        rendered = raw_image.postprocess(
            half_size=True,
            output_bps=8,
            use_camera_wb=True,
        )
        image = Image.fromarray(rendered)
        hashes = _hash_image(image, max_pixels)
        image.close()

    after_path = _safe_resolved_path(root, file_path)
    after = after_path.stat()
    if stat_signature(before) != stat_signature(after):
        raise ImageChangedDuringAnalysisError(
            'El archivo RAW cambió durante el análisis visual.'
        )
    return hashes


def compute_visual_hashes(
    root: Path,
    file_path: Path,
    max_pixels: int = 40000000
) -> tuple:
    """Decode and hash an image without writing to the source file."""
    root = root.resolve(strict=True)
    file_path = _safe_resolved_path(root, file_path)
    initial_signature = stat_signature(file_path.stat())
    errors = []

    if file_path.suffix.lower() in _RAW_EXTENSIONS:
        try:
            hashes = _hash_with_rawpy(file_path, max_pixels, root)
        except Exception as exc:
            errors.append(exc)
        else:
            return hashes[0], hashes[1], signature_token(file_path.stat())

    try:
        hashes = _hash_with_pillow(file_path, max_pixels, root)
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as exc:
        errors.append(exc)
    else:
        return hashes[0], hashes[1], signature_token(file_path.stat())

    if file_path.suffix.lower() not in _RAW_EXTENSIONS:
        try:
            hashes = _hash_with_rawpy(file_path, max_pixels, root)
        except Exception as exc:
            errors.append(exc)
        else:
            return hashes[0], hashes[1], signature_token(file_path.stat())

    final_signature = stat_signature(file_path.stat())
    if initial_signature != final_signature:
        raise ImageChangedDuringAnalysisError(
            'El archivo cambió durante el análisis visual.'
        )
    message = '; '.join(str(error) for error in errors if str(error))
    raise UnsupportedImageError(
        message or 'El archivo no puede decodificarse como imagen compatible.'
    )
