"""Diagnóstico aislado de ExifTool. El informe JSON se emite por stdout."""

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from threading import Thread
from time import monotonic


EXTENSIONS = frozenset("""
    .jpg .jpeg .heic .heif .avif .png .tif .tiff .webp .dng .crw .cr2 .cr3 .nef .nrw
    .arw .raf .rw2 .orf .pef .srw .raw .3fr .erf .fff .iiq .mos .rwl .x3f
    .mp4 .mov .m4v .mkv .avi .webm .mts .m2ts .mpg .mpeg .wmv .3gp .xmp
""".split())
FILE_TAGS = ('FileType', 'FileTypeExtension', 'MIMEType')
IMAGE_TAGS = (
    'Make', 'Model', 'Lens', 'LensModel', 'LensID', 'ImageWidth', 'ImageHeight',
    'ExifImageWidth', 'ExifImageHeight', 'Orientation', 'Rotation', 'ISO',
    'FNumber', 'Aperture', 'ExposureTime', 'ShutterSpeed', 'FocalLength',
    'FocalLengthIn35mmFormat', 'GPSLatitude', 'GPSLongitude', 'GPSAltitude',
    'GPSLatitudeRef', 'GPSLongitudeRef', 'GPSAltitudeRef', 'GPSCoordinates',
)
VIDEO_TAGS = (
    'Duration', 'TrackDuration', 'MediaDuration', 'VideoFrameRate', 'CompressorID',
    'CompressorName', 'VideoCodec', 'AudioFormat', 'AudioCodec', 'AudioChannels',
    'AudioSampleRate', 'AvgBitrate', 'ImageSize', 'SourceImageWidth', 'SourceImageHeight',
)
EDITORIAL_TAGS = (
    'IPTC:City', 'IPTC:Province-State', 'IPTC:Country-PrimaryLocationName',
    'XMP:City', 'XMP:State', 'XMP:Country', 'XMP:Location', 'IPTC:Sub-location',
    'IPTC:ObjectName', 'IPTC:Headline', 'IPTC:Caption-Abstract', 'IPTC:Keywords',
    'IPTC:By-line', 'IPTC:CopyrightNotice', 'IPTC:DateCreated', 'IPTC:TimeCreated',
    'XMP:Title', 'XMP:Description', 'XMP:Subject', 'XMP:HierarchicalSubject',
    'XMP:Creator', 'XMP:Rights', 'XMP:Rating', 'XMP:Label',
)
DATE_TAGS = (
    'DateTimeOriginal', 'SubSecDateTimeOriginal', 'CreationDate', 'DateCreated',
    'CreateDate', 'SubSecCreateDate', 'DateTimeDigitized', 'MediaCreateDate',
    'TrackCreateDate', 'ModifyDate',
)
OFFSET_TAGS = {
    'DateTimeOriginal': 'OffsetTimeOriginal',
    'CreateDate': 'OffsetTimeDigitized',
    'DateTimeDigitized': 'OffsetTimeDigitized',
    'ModifyDate': 'OffsetTime',
}
OFFSET = re.compile(r'(?:Z|[+-]\d{2}:?\d{2})$', re.IGNORECASE)
MAX_ENTRIES = 1000


def extract_batch(executable, paths, timeout, byte_limit, *, poll=None, process_options=None,
                  abort_worker=None):
    """Run one read-only request for explicit paths."""
    tags = FILE_TAGS + IMAGE_TAGS + VIDEO_TAGS + EDITORIAL_TAGS + DATE_TAGS
    tags += tuple(OFFSET_TAGS.values()) + ('Warning', 'Error')
    command = [
        executable, '-config', '', '-charset', 'filename=UTF8', '-@', '-',
        '-json', '-G0:1:4', '-n', '-struct',
        *('-' + tag for tag in dict.fromkeys(tags)),
    ]
    output, errors = run_exiftool(command, paths, timeout, byte_limit,
                                   poll=poll, process_options=process_options,
                                   abort_worker=abort_worker)
    if output is None:
        return [], errors
    try:
        records = json.loads(output)
        if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
            raise ValueError
    except (ValueError, RecursionError):
        return [], ['invalid_json']
    return records, errors


def run_exiftool(command, paths, timeout, byte_limit, *, poll=None, process_options=None,
                 abort_worker=None):
    """Cap stdout while the process runs. Discard stderr, which may contain paths."""
    output = bytearray()
    errors = []

    def read_output():
        try:
            while chunk := process.stdout.read1(min(8192, byte_limit + 1 - len(output))):
                if len(output) + len(chunk) > byte_limit:
                    errors.append('output_limit')
                    process.kill()
                    break
                output.extend(chunk)
        except ProcessLookupError:
            pass
        except OSError:
            errors.append('read_error')

    # Solo contiene la ruta. Los metadatos nunca se escriben en este archivo.
    with tempfile.TemporaryFile() as args:
        for path in paths:
            value = str(path)
            if not path.is_absolute() or any(char in value for char in '\r\n\x00'):
                raise ValueError('Ruta de extracción inválida.')
            args.write((value + '\n').encode('utf-8'))
        args.seek(0)
        with subprocess.Popen(command, stdin=args, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, **(process_options or {})) as process:
            reader = Thread(target=read_output)
            reader.start()
            try:
                deadline = monotonic() + timeout
                while True:
                    if poll:
                        poll()
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    try:
                        process.wait(timeout=min(remaining, 0.25) if poll else remaining)
                        break
                    except subprocess.TimeoutExpired:
                        if not poll or monotonic() >= deadline:
                            raise
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                errors.append('timeout')
            finally:
                # This handle belongs to the subprocess we launched. Reap it
                # before propagating a stop request or a lost worker lease.
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if abort_worker:
                    reader.join(timeout=2)
                    if reader.is_alive():
                        # A descendant still has the pipe open. Exiting the
                        # dedicated worker releases its process containment.
                        abort_worker(1)
                else:
                    reader.join()

    if errors:
        return None, errors
    if process.returncode:
        errors.append('nonzero_exit')
    return output, errors


def extract(executable, path, timeout, byte_limit):
    records, errors = extract_batch(executable, [path], timeout, byte_limit)
    if len(records) != 1 and not errors:
        errors.append('invalid_json')
    messages = {
        'output_limit': 'La respuesta de ExifTool superó el límite de bytes.',
        'read_error': 'No se pudo leer la respuesta de ExifTool.',
        'timeout': 'Se agotó el tiempo de extracción.',
        'nonzero_exit': 'ExifTool terminó con un código de error.',
        'invalid_json': 'ExifTool no devolvió un objeto JSON válido para el archivo.',
    }
    return records[0] if len(records) == 1 else {}, [messages[error] for error in errors]


def tag_name(key):
    return key.rsplit(':', 1)[-1]


def select_tags(tags, names):
    return {key: value for key, value in tags.items() if tag_name(key) in names}


def capture_dates(tags):
    dates = []
    for key, value in tags.items():
        name = tag_name(key)
        if name not in DATE_TAGS or not isinstance(value, str):
            continue
        inline = OFFSET.search(value)
        group = key.rpartition(':')[0]
        offset_key = group + ':' + OFFSET_TAGS[name] if group and name in OFFSET_TAGS else None
        separate = tags.get(offset_key)
        time_key = group + ':TimeCreated' if key.startswith('IPTC:') and name == 'DateCreated' else None
        time_value = tags.get(time_key)
        if isinstance(time_value, str):
            offset_key = time_key
            separate = time_value
        offset_match = (
            (OFFSET.search(separate) if offset_key == time_key else OFFSET.fullmatch(separate))
            if isinstance(separate, str) else None
        )
        dates.append({
            'source': key,
            'original': value,
            'original_time': time_value,
            'timezone': 'inline' if inline else 'separate_tag' if offset_match else 'unknown',
            'offset': inline.group() if inline else offset_match.group() if offset_match else None,
            'offset_source': key if inline else offset_key if offset_match else None,
        })
    dates.sort(key=lambda date: DATE_TAGS.index(tag_name(date['source'])))
    return dates


def diagnose_file(executable, path, timeout, byte_limit):
    started = monotonic()
    try:
        tags, warnings = extract(executable, path, timeout, byte_limit)
    except (OSError, UnicodeError):
        tags, warnings = {}, ['No se pudo ejecutar ExifTool o abrir su entrada.']
    errors = select_tags(tags, {'Error'})
    format_tags = select_tags(tags, FILE_TAGS)
    dates = capture_dates(tags)
    image = select_tags(tags, IMAGE_TAGS)
    video = select_tags(tags, VIDEO_TAGS)
    editorial_names = {tag_name(tag) for tag in EDITORIAL_TAGS}
    xmp = {key: value for key, value in tags.items()
           if key.startswith('XMP:') and tag_name(key) in editorial_names}
    iptc = {key: value for key, value in tags.items()
            if key.startswith('IPTC:') and tag_name(key) in editorial_names}
    status = 'error' if warnings or errors else (
        'processed' if dates or image or video or xmp or iptc else 'no_metadata'
    )
    warnings.extend(str(value) for value in select_tags(tags, {'Warning', 'Error'}).values())
    return {
        'file': path.name,
        'status': status,
        'elapsed_ms': round((monotonic() - started) * 1000, 3),
        'format': format_tags,
        'date_candidates': dates,
        'image_and_gps': image,
        'video': video,
        'iptc': iptc,
        'xmp': xmp,
        'warnings': warnings,
    }


def encode_report(report):
    # Incluye el propio campo json_bytes y el salto de línea final en la medida.
    report['json_bytes'] = 0
    while True:
        output = (json.dumps(report, ensure_ascii=False, separators=(',', ':')) + '\n').encode('utf-8')
        if report['json_bytes'] == len(output):
            return output
        report['json_bytes'] = len(output)


def is_link_or_reparse(info):
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def run_diagnostic(options, executable, folder):
    started = monotonic()
    deadline = started + options.total_timeout
    report = {'files': [], 'attempted': 0, 'elapsed_ms': 0, 'stop_reason': 'completed'}
    try:
        with os.scandir(folder) as entries:
            for index, entry in enumerate(entries):
                remaining = deadline - monotonic()
                if remaining <= 0 or index >= MAX_ENTRIES:
                    report['stop_reason'] = 'total_timeout' if remaining <= 0 else 'entry_limit'
                    break
                path = Path(entry.path)
                if path.suffix.lower() not in EXTENSIONS or '\n' in entry.name or '\r' in entry.name:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or is_link_or_reparse(info):
                    continue
                if report['attempted'] >= options.max_files:
                    report['stop_reason'] = 'file_limit'
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    report['stop_reason'] = 'total_timeout'
                    break
                result = diagnose_file(
                    executable, path, min(remaining, options.timeout), options.max_json_bytes,
                )
                report['attempted'] += 1
                # Deja margen para el tiempo total y la causa final del paro.
                report['files'].append(result)
                if len(encode_report(report)) > options.max_json_bytes - 128:
                    report['files'].pop()
                    report['stop_reason'] = 'json_limit'
                    break
    except OSError:
        report['stop_reason'] = 'folder_read_error'
    if report['stop_reason'] == 'completed' and monotonic() >= deadline:
        report['stop_reason'] = 'total_timeout'
    report['elapsed_ms'] = round((monotonic() - started) * 1000, 3)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path, help='Carpeta explícita de muestras. Sin subcarpetas.')
    parser.add_argument('--exiftool', help='Ruta a exiftool.exe. Por defecto, se busca en PATH.')
    parser.add_argument('--max-files', type=int, default=20, metavar='N')
    parser.add_argument('--timeout', type=int, default=10, metavar='SEGUNDOS')
    parser.add_argument('--total-timeout', type=int, default=60, metavar='SEGUNDOS')
    parser.add_argument('--max-json-bytes', type=int, default=262144, metavar='BYTES')
    options = parser.parse_args(argv)
    if not (
        1 <= options.max_files <= 100 and 1 <= options.timeout <= 60
        and 1 <= options.total_timeout <= 300 and 4096 <= options.max_json_bytes <= 1048576
    ):
        parser.error('Límites permitidos: 1–100 archivos, 1–60 s por archivo, '
                     '1–300 s total y 4096–1048576 bytes.')
    executable = options.exiftool or shutil.which('exiftool')
    if not executable:
        parser.error('ExifTool no está en PATH. Indica el ejecutable mediante --exiftool.')
    executable = Path(executable).absolute()
    if not executable.is_file() or (os.name == 'nt' and executable.suffix.lower() != '.exe'):
        parser.error('Indica una ruta válida al ejecutable ExifTool.')
    folder = options.folder.absolute()
    try:
        info = folder.lstat()
    except OSError:
        parser.error('No se pudo abrir la carpeta de muestras.')
    if not stat.S_ISDIR(info.st_mode) or is_link_or_reparse(info):
        parser.error('La carpeta de muestras debe ser un directorio directo, sin enlaces ni puntos de reanálisis.')
    report = run_diagnostic(options, executable, folder)
    sys.stdout.buffer.write(encode_report(report))
    if report['stop_reason'] != 'completed' or any(file['status'] == 'error' for file in report['files']):
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
