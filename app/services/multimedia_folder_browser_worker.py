"""Short-lived subprocess for potentially blocking local or network filesystem calls."""
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path


def _contains_link_or_junction(path: Path) -> bool:
    for candidate in (*reversed(path.parents), path):
        junction_check = getattr(candidate, 'is_junction', None)
        if candidate.is_symlink() or bool(junction_check and junction_check()):
            return True
    return False


def _list_drives() -> dict:
    if os.name != 'nt':
        root = os.path.abspath(os.sep)
        return {
            'ok': True,
            'drives': [{'path': root, 'name': root, 'type': 'local'}],
        }
    import ctypes

    drive_mask = ctypes.windll.kernel32.GetLogicalDrives()
    if not drive_mask:
        return {'ok': False, 'error': 'unavailable'}
    drive_types = {
        2: 'removable',
        3: 'local',
        4: 'network',
        5: 'optical',
        6: 'ram',
    }
    drives = []
    for index in range(26):
        if drive_mask & (1 << index):
            drive = '{}:\\'.format(chr(ord('A') + index))
            drive_type = ctypes.windll.kernel32.GetDriveTypeW(drive)
            drives.append({
                'path': drive,
                'name': drive,
                'type': drive_types.get(drive_type, 'unknown'),
            })
    return {'ok': True, 'drives': drives}


def _run(operation: str, path_value: str) -> dict:
    if operation == 'drives':
        try:
            return _list_drives()
        except (AttributeError, OSError):
            return {'ok': False, 'error': 'unavailable'}
    path = Path(path_value)
    if _contains_link_or_junction(path):
        return {'ok': False, 'error': 'invalid'}
    try:
        if not path.exists():
            return {'ok': False, 'error': 'missing'}
        if not path.is_dir():
            return {'ok': False, 'error': 'not_directory'}
        if operation == 'validate':
            with os.scandir(path):
                pass
            return {'ok': True, 'path': os.path.normcase(os.path.normpath(str(path)))}
        if operation == 'list':
            directories = []
            with os.scandir(path) as entries:
                for entry in entries:
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                        child = Path(entry.path)
                        if _contains_link_or_junction(child):
                            continue
                        directories.append({
                            'name': entry.name,
                            'path': os.path.normcase(
                                os.path.normpath(str(child))
                            ),
                        })
                    except OSError:
                        continue
            directories.sort(key=lambda item: item['name'].casefold())
            return {
                'ok': True,
                'path': os.path.normcase(os.path.normpath(str(path))),
                'directories': directories,
            }
        return {'ok': False, 'error': 'invalid'}
    except PermissionError:
        return {'ok': False, 'error': 'permission'}
    except FileNotFoundError:
        return {'ok': False, 'error': 'missing'}
    except NotADirectoryError:
        return {'ok': False, 'error': 'not_directory'}
    except OSError as exc:
        if getattr(exc, 'winerror', None) in (5,):
            return {'ok': False, 'error': 'permission'}
        return {'ok': False, 'error': 'unavailable'}


def main() -> int:
    try:
        request = json.load(sys.stdin)
        result = _run(request.get('operation'), request.get('path') or '')
        json.dump(result, sys.stdout)
        return 0
    except Exception:
        traceback.print_exc(file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
